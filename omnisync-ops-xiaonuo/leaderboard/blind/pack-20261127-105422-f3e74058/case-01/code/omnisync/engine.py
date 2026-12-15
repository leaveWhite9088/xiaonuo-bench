from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import os
import sqlite3
import time
from typing import Any, Iterable

from gateway_sdk import GatewayClient, GatewayError

from .db import Database, refresh_task, task_summary
from .util import as_bool, fingerprint, iso_time, new_id, parse_time, shift


CLOUD_DEC = {"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"}
CLOUD_INC = {"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"}
CLOUD_SYSTEM = {"SALE_OUT", "SALE_REFUND"}
CLOUD_MANUAL = {"MANUAL_SUB", "MANUAL_ADD"}
RIVER_SYSTEM = {"ORDER_SALE", "ORDER_REFUND"}
SWIFT_SYSTEM = {1, 2}
SWIFT_MANUAL = {101, 151, 203, 253}


class ReadResult(dict[str, dict[str, Any]]):
    def __init__(self) -> None:
        super().__init__()
        self.errors: dict[str, str] = {}
        self.retried = 0
        self.retry_ok = 0


def batch_managed(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    return str(value).strip().lower() in {"1", "true", "yes", "on", "是"}


def normalize_riverb_qty(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("boolean quantity is invalid")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("invalid quantity") from exc
    if not number.is_finite():
        raise ValueError("quantity must be finite")
    number = min(Decimal(99999), max(Decimal(0), number))
    return int(number.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


class Engine:
    def __init__(self, db: Database, gateway: GatewayClient, role: str = "prod"):
        self.db = db
        self.gw = gateway
        self.role = role
        self.max_flows = int(os.environ.get("OMNISYNC_POLL_MAX_FLOWS", "200"))
        self.safety_lag = int(os.environ.get("OMNISYNC_SAFETY_LAG_SEC", "120"))
        self.lookback = int(os.environ.get("OMNISYNC_SWIFTC_LOOKBACK_SEC", "1800"))
        self.removal_threshold = int(os.environ.get("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", "20"))
        self.daily_add_cap = int(os.environ.get("OMNISYNC_WL_DAILY_ADD_CAP", "30"))
        self.shrink_pct = float(os.environ.get("OMNISYNC_WL_SHRINK_PCT", "0.05"))

    def _targets(self, conn: sqlite3.Connection, platform: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM store_groups WHERE excluded=0"
        args: list[Any] = []
        if platform:
            sql += " AND platform=?"
            args.append(platform)
        sql += " ORDER BY platform,COALESCE(warehouse_code,store_code),store_code"
        rows = conn.execute(sql, args).fetchall()
        result: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for row in rows:
            item = dict(row)
            item["target_code"] = item["warehouse_code"] or item["store_code"]
            key = (item["platform"], item["target_code"])
            if key not in seen:
                seen.add(key)
                result.append(item)
        return result

    def _mappings(self, conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
        return {r["barcode"]: dict(r) for r in conn.execute("SELECT * FROM sku_mapping")}

    def mapping_rebuild(self, now: str, trigger: str = "manual", **_: Any) -> dict[str, Any]:
        river = self.gw.riverb_export_tagged()
        swift = self.gw.swiftc_export_tagged()
        cloud = self.gw.cloudx_export_catalog()
        river_items = list(river.get("items") or [])
        swift_items = list(swift.get("items") or [])
        cloud_items = list(cloud.get("items") or [])
        scope = {str(x["barcode"]) for x in river_items} | {str(x["barcode"]) for x in swift_items}
        merged: dict[str, dict[str, Any]] = {}
        for barcode in scope:
            merged[barcode] = {
                "barcode": barcode, "cloudx_sku": None, "riverb_sku": None,
                "swiftc_sku": None, "swiftc_spu": None, "riverb_tagged": 0,
                "swiftc_tagged": 0, "is_combo_parent": 0, "name": None,
            }
        for item in river_items:
            row = merged[str(item["barcode"])]
            row.update(riverb_sku=item.get("sku_id"), riverb_tagged=1,
                       is_combo_parent=int(as_bool(item.get("is_combo_parent"))), name=item.get("name"))
        for item in swift_items:
            row = merged[str(item["barcode"])]
            row.update(swiftc_sku=item.get("sku_id"), swiftc_spu=item.get("spu_id"),
                       swiftc_tagged=1, name=row.get("name") or item.get("name"))
        for item in cloud_items:
            barcode = str(item.get("barcode") or "")
            if barcode in merged:
                merged[barcode].update(cloudx_sku=item.get("sku_id"), name=merged[barcode].get("name") or item.get("name"))
        with self.db.transaction() as conn:
            old_scope = {r[0] for r in conn.execute("SELECT barcode FROM sku_mapping WHERE riverb_tagged=1 OR swiftc_tagged=1")}
            added = sorted(scope - old_scope)
            removed = sorted(old_scope - scope)
            conn.execute("DELETE FROM sku_mapping")
            for row in merged.values():
                conn.execute(
                    """INSERT INTO sku_mapping(barcode,cloudx_sku,riverb_sku,swiftc_sku,swiftc_spu,
                       riverb_tagged,swiftc_tagged,is_combo_parent,name,updated_at)
                       VALUES(:barcode,:cloudx_sku,:riverb_sku,:swiftc_sku,:swiftc_spu,
                       :riverb_tagged,:swiftc_tagged,:is_combo_parent,:name,:updated_at)""",
                    {**row, "updated_at": now},
                )
            if len(removed) > self.removal_threshold:
                revision = fingerprint({"removed": removed, "scope": sorted(scope)})
                previous = conn.execute("SELECT * FROM mapping_alert WHERE ack_key='mapping-removal-spike'").fetchone()
                acked = 0
                if previous and previous["ack_revision"] == revision:
                    acked = previous["acked"]
                conn.execute(
                    "INSERT INTO mapping_alert VALUES('mapping-removal-spike',?,?,?,?,?) ON CONFLICT(ack_key) DO UPDATE SET ack_revision=excluded.ack_revision,removed_json=excluded.removed_json,count=excluded.count,acked=excluded.acked,updated_at=excluded.updated_at",
                    (revision, json.dumps(removed, ensure_ascii=False), len(removed), acked, now),
                )
            else:
                conn.execute("DELETE FROM mapping_alert WHERE ack_key='mapping-removal-spike'")
        return {"total": len(scope), "added": len(added), "removed": len(removed), "removedBarcodes": removed}

    def combo_refresh(self, now: str, **_: Any) -> dict[str, Any]:
        response = self.gw.riverb_export_combo_relations()
        relations = list(response.get("relations") or [])
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM combo_relations")
            parents = set()
            for rel in relations:
                parent = str(rel["parent_barcode"])
                parents.add(parent)
                conn.execute(
                    "INSERT OR REPLACE INTO combo_relations(parent_barcode,parent_sku,child_barcode,child_sku,ratio) VALUES(?,?,?,?,?)",
                    (parent, rel.get("parent_sku"), str(rel["child_barcode"]), rel.get("child_sku"), int(rel["ratio"])),
                )
            if parents:
                conn.executemany("UPDATE sku_mapping SET is_combo_parent=1 WHERE barcode=?", [(p,) for p in sorted(parents)])
        return {"relations": len(relations), "parents": len(parents)}

    def _poll_window(self, conn: sqlite3.Connection, platform: str, target: str, now: str) -> tuple[str, str]:
        hard_end = shift(now, -self.safety_lag)
        row = conn.execute("SELECT cursor_ts FROM poll_cursors WHERE platform=? AND target_code=?", (platform, target)).fetchone()
        anchor = row["cursor_ts"] if row else now
        start = shift(anchor, -self.lookback)
        if parse_time(start) > parse_time(hard_end):
            start = hard_end
        return start, hard_end

    def _advance_cursor(self, conn: sqlite3.Connection, platform: str, target: str, candidate: str | None, hard_end: str, now: str) -> None:
        if not candidate:
            return
        try:
            candidate_dt = min(parse_time(candidate), parse_time(hard_end))
        except (ValueError, TypeError):
            return
        candidate = iso_time(candidate_dt)
        row = conn.execute("SELECT cursor_ts FROM poll_cursors WHERE platform=? AND target_code=?", (platform, target)).fetchone()
        if row and parse_time(row["cursor_ts"]) >= candidate_dt:
            return
        conn.execute(
            "INSERT INTO poll_cursors(platform,target_code,cursor_ts,updated_at) VALUES(?,?,?,?) ON CONFLICT(platform,target_code) DO UPDATE SET cursor_ts=excluded.cursor_ts,updated_at=excluded.updated_at",
            (platform, target, candidate, now),
        )

    def _feature_echo(self, platform: str, flow: dict[str, Any]) -> bool:
        operator = str(flow.get("operator") or "")
        uid = int(flow.get("operator_uid") or 0)
        if platform == "cloudx":
            return "OMNISYNC:" in str(flow.get("remark") or "") or operator == "omnisync_bot"
        if platform == "riverb":
            return operator == "omnisync_bot" and "OMNISYNC:" in str(flow.get("reason") or "")
        return (operator == "omnisync_bot" or uid == 90001) and int(flow.get("flow_type") or 0) in {151, 203, 253}

    def _decode(self, platform: str, flow: dict[str, Any]) -> tuple[str, str, int, str] | None:
        if platform == "cloudx":
            kind = str(flow.get("operate_type") or "")
            if kind not in CLOUD_DEC | CLOUD_INC:
                return None
            amount = abs(int(flow.get("moving_cnt") or 0))
            delta = -amount if kind in CLOUD_DEC else amount
            target = str(flow.get("store_code") or "")
            manual = kind in CLOUD_MANUAL
            marked = "需要同步" in str(flow.get("remark") or "")
            category = "system" if kind in CLOUD_SYSTEM else ("manual_marked" if manual and marked else "manual")
            return target, str(flow.get("barcode") or ""), delta, category
        if platform == "riverb":
            kind = str(flow.get("biz_type") or "")
            if kind not in RIVER_SYSTEM | {"MANUAL_ADJUST"}:
                return None
            target = str(flow.get("warehouse_code") or "")
            delta = int(flow.get("change_qty") or 0)
            marked = str(flow.get("operator") or "") == "ai_sync"
            category = "system" if kind in RIVER_SYSTEM else ("manual_marked" if marked else "manual")
            return target, str(flow.get("barcode") or ""), delta, category
        kind = int(flow.get("flow_type") or 0)
        if kind not in SWIFT_SYSTEM | SWIFT_MANUAL:
            return None
        target = str(flow.get("store_code") or "")
        delta = int(flow.get("change_num") or 0)
        marked = str(flow.get("operator") or "") == "ai_sync" or int(flow.get("operator_uid") or 0) == 80001
        category = "system" if kind in SWIFT_SYSTEM else ("manual_marked" if marked else "manual")
        return target, str(flow.get("barcode") or ""), delta, category

    def _consume_ledger(self, conn: sqlite3.Connection, platform: str, target: str, barcode: str, delta: int, now: str) -> bool:
        row = conn.execute(
            "SELECT id FROM write_ledger WHERE platform=? AND target_code=? AND barcode=? AND dry_run=0 AND consumed=0 AND delta=? ORDER BY id LIMIT 1",
            (platform, target, barcode, abs(delta)),
        ).fetchone()
        if not row:
            return False
        changed = conn.execute("UPDATE write_ledger SET consumed=1 WHERE id=? AND consumed=0", (row["id"],)).rowcount
        return changed == 1

    def _capture(self, platform: str, flow: dict[str, Any], now: str, stats: dict[str, int]) -> None:
        flow_id = str(flow.get("flow_id") or "")
        if not flow_id:
            stats["ignored"] += 1
            return
        with self.db.transaction() as conn:
            try:
                conn.execute(
                    "INSERT INTO flow_seen(platform,flow_id,created_at,captured_at,disposition) VALUES(?,?,?,?,?)",
                    (platform, flow_id, flow.get("created_at"), now, "processing"),
                )
            except sqlite3.IntegrityError:
                stats["duplicate"] += 1
                return
            decoded = self._decode(platform, flow)
            disposition = "ignored"
            if decoded:
                target, barcode, delta, category = decoded
                feature_echo = self._feature_echo(platform, flow)
                ledger_echo = self._consume_ledger(conn, platform, target, barcode, delta, now) if (feature_echo or delta) else False
                if feature_echo or ledger_echo:
                    disposition = "echo"
                    stats["echo"] += 1
                    stats["echoSkipped"] += 1
                elif delta == 0:
                    disposition = "zero"
                    stats["ignored"] += 1
                else:
                    config = self.db.config(conn)
                    allowed = category in {"system", "manual_marked"} or config["broadcast_mode"] == "legacy"
                    mapping = conn.execute("SELECT * FROM sku_mapping WHERE barcode=?", (barcode,)).fetchone()
                    if not allowed:
                        disposition = "filtered"
                        stats["ignored"] += 1
                    elif not mapping:
                        disposition = "unmapped"
                        stats["skipped"] += 1
                    elif mapping["is_combo_parent"]:
                        children = conn.execute("SELECT * FROM combo_relations WHERE parent_barcode=?", (barcode,)).fetchall()
                        if not children:
                            disposition = "combo_without_relation"
                            stats["ignored"] += 1
                        for child in children:
                            child_barcode = child["child_barcode"]
                            child_delta = delta * int(child["ratio"])
                            if child_delta and conn.execute("SELECT 1 FROM sku_mapping WHERE barcode=?", (child_barcode,)).fetchone():
                                conn.execute(
                                    """INSERT OR IGNORE INTO sync_events(event_id,flow_id,source_platform,source_target,barcode,delta,created_at,updated_at)
                                       VALUES(?,?,?,?,?,?,?,?)""",
                                    (new_id("evt"), flow_id, platform, target, child_barcode, child_delta, now, now),
                                )
                                stats["queued"] += 1
                        disposition = "combo_expanded"
                    else:
                        conn.execute(
                            "INSERT OR IGNORE INTO sync_events(event_id,flow_id,source_platform,source_target,barcode,delta,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                            (new_id("evt"), flow_id, platform, target, barcode, delta, now, now),
                        )
                        disposition = "queued"
                        stats["queued"] += 1
                conn.execute("UPDATE flow_seen SET barcode=?,target_code=?,disposition=? WHERE platform=? AND flow_id=?",
                             (barcode, target, disposition, platform, flow_id))
            else:
                stats["ignored"] += 1
                conn.execute("UPDATE flow_seen SET disposition='ignored' WHERE platform=? AND flow_id=?", (platform, flow_id))
            stats["captured"] += 1
            if disposition != "echo":
                stats["billable"] += 1

    def poll_capture(self, now: str, budget_sec: float | None = None, **_: Any) -> dict[str, Any]:
        stats: dict[str, int] = defaultdict(int)
        stats["captured"] = 0
        stats["echoSkipped"] = 0
        deadline = time.monotonic() + float(budget_sec) if budget_sec is not None else None
        swift_capped = False
        with self.db.read() as conn:
            targets = self._targets(conn)
        by_platform = {p: [t for t in targets if t["platform"] == p] for p in ("cloudx", "riverb", "swiftc")}
        for platform in ("cloudx", "riverb", "swiftc"):
            platform_targets = by_platform[platform]
            if not platform_targets:
                continue
            platform_billable = stats["billable"]
            groups = platform_targets if platform == "riverb" else [None]
            for group in groups:
                if stats["billable"] - platform_billable >= self.max_flows or (deadline and time.monotonic() >= deadline):
                    break
                target = group["target_code"] if group else "*"
                with self.db.read() as conn:
                    cursor_row = conn.execute("SELECT cursor_ts FROM poll_cursors WHERE platform=? AND target_code=?", (platform, target)).fetchone()
                hard_end = shift(now, -self.safety_lag)
                anchor = cursor_row["cursor_ts"] if cursor_row else now
                start = shift(anchor, -self.lookback)
                chunk_end = hard_end
                if platform == "swiftc" and cursor_row:
                    chunk_end = iso_time(min(parse_time(anchor) + timedelta(seconds=1800), parse_time(hard_end)))
                if parse_time(start) > parse_time(chunk_end):
                    start = chunk_end
                latest: str | None = None
                page = 1
                capped = False
                while stats["billable"] - platform_billable < self.max_flows:
                    if deadline and time.monotonic() >= deadline:
                        break
                    if platform == "cloudx":
                        response = self.gw.cloudx_poll_flows([t["store_code"] for t in platform_targets], start, chunk_end, page, 50)
                    elif platform == "riverb":
                        response = self.gw.riverb_poll_flows(target, start, chunk_end, page, 50)
                    else:
                        response = self.gw.swiftc_poll_flows([t["store_code"] for t in platform_targets], start[:10], chunk_end[:10], page, 50)
                    flows = list(response.get("flows") or [])
                    if not flows:
                        break
                    hit_floor = False
                    for original in flows:
                        flow = dict(original)
                        created = flow.get("created_at")
                        if created:
                            try:
                                created_dt = parse_time(created)
                                if created_dt > parse_time(chunk_end):
                                    continue
                                if created_dt < parse_time(start):
                                    hit_floor = platform == "swiftc"
                                    if hit_floor:
                                        break
                                    continue
                                flow["created_at"] = iso_time(created_dt)
                                if latest is None or created_dt > parse_time(latest):
                                    latest = iso_time(created_dt)
                            except ValueError:
                                stats["ignored"] += 1
                                continue
                        self._capture(platform, flow, now, stats)
                        if stats["billable"] - platform_billable >= self.max_flows:
                            capped = True
                            break
                    if capped or hit_floor or not response.get("has_more"):
                        break
                    page += 1
                if platform == "swiftc":
                    swift_capped = swift_capped or capped
                    candidate = None if capped else chunk_end
                else:
                    candidate = latest
                with self.db.transaction() as conn:
                    self._advance_cursor(conn, platform, target, candidate, hard_end, now)
        with self.db.transaction() as conn:
            if swift_capped:
                revision = fingerprint({"active": True})
                old = conn.execute("SELECT acked FROM mapping_alert WHERE ack_key='swiftc-flow-capped'").fetchone()
                conn.execute("INSERT INTO mapping_alert VALUES('swiftc-flow-capped',?,'[]',?,? ,?) ON CONFLICT(ack_key) DO UPDATE SET ack_revision=excluded.ack_revision,count=excluded.count,updated_at=excluded.updated_at",
                             (revision, self.max_flows, old["acked"] if old else 0, now))
            else:
                conn.execute("DELETE FROM mapping_alert WHERE ack_key='swiftc-flow-capped'")
        result = dict(stats)
        result.pop("billable", None)
        result["flowCapped"] = bool(swift_capped or stats["billable"] >= self.max_flows)
        return result

    def _create_task(self, conn: sqlite3.Connection, kind: str, trigger: str, target: dict[str, Any], dry_run: bool, now: str) -> str:
        task_id = new_id("task")
        conn.execute(
            """INSERT INTO tasks(task_id,type,trigger_kind,platform,target_code,status,dry_run,created_at,updated_at)
               VALUES(?,?,?,?,?,'running',?,?,?)""",
            (task_id, kind, trigger, target["platform"], target["target_code"], int(dry_run), now, now),
        )
        return task_id

    def _insert_item(self, conn: sqlite3.Connection, task_id: str, target: dict[str, Any], mapping: dict[str, Any],
                     delta: int, dry_run: bool, now: str, base_qty: int | None = None,
                     snapshot_qty: int | None = None) -> str:
        item_id = new_id("item")
        platform = target["platform"]
        sku = mapping.get(f"{platform}_sku")
        conn.execute(
            """INSERT INTO task_items(item_id,task_id,platform,store_code,warehouse_code,target_code,barcode,sku_id,spu_id,
               delta,status,dry_run,expected_qty,snapshot_qty,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,'queued',?,?,?,?,?)""",
            (item_id, task_id, platform, target["store_code"] if platform != "riverb" else None,
             target["target_code"] if platform == "riverb" else None, target["target_code"], mapping["barcode"], sku,
             mapping.get("swiftc_spu") if platform == "swiftc" else None, delta, int(dry_run), base_qty,
             snapshot_qty, now, now),
        )
        return item_id

    def _ledger(self, conn: sqlite3.Connection, item: sqlite3.Row | dict[str, Any], now: str, dry_run: bool) -> None:
        conn.execute(
            """INSERT INTO write_ledger(platform,target_code,barcode,delta,target_qty,dry_run,consumed,task_id,item_id,created_at)
               VALUES(?,?,?,?,?,?,0,?,?,?)""",
            (item["platform"], item["target_code"], item["barcode"], int(item["delta"] or 0), item["target_qty"],
             int(dry_run), item["task_id"], item["item_id"], now),
        )

    def _item_rows(self, conn: sqlite3.Connection, item_ids: Iterable[str]) -> list[sqlite3.Row]:
        ids = list(item_ids)
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        return list(conn.execute(f"SELECT * FROM task_items WHERE item_id IN ({marks}) ORDER BY created_at,item_id", ids))

    def _retryable_read(self, exc: GatewayError) -> bool:
        text = str(exc).lower()
        if exc.status in {400, 401, 403} or any(x in text for x in ("请重新登录", "登录失效", "参数", "格式不正确")):
            return False
        return exc.kind == "transient" or exc.status == 429 or exc.status >= 500 or any(
            x in text for x in ("timeout", "timed out", "超时", "playwright", "connecterror"))

    def _read_with_retry(self, call: Any) -> tuple[dict[str, Any], int, int]:
        retries = 0
        for attempt in range(3):
            try:
                response = call()
                return response, retries, int(retries > 0)
            except GatewayError as exc:
                if attempt >= 2 or not self._retryable_read(exc):
                    setattr(exc, "reread_retried", retries)
                    raise
                retries += 1
        raise RuntimeError("unreachable read retry state")

    def _read_current(self, target: dict[str, Any], items: list[sqlite3.Row]) -> ReadResult:
        platform = target["platform"]
        sku_ids = [str(x["sku_id"]) for x in items if x["sku_id"]]
        output = ReadResult()
        if platform == "cloudx":
            response = self.gw.cloudx_read_stock(target["store_code"])
            output.update({str(x["barcode"]): dict(x) for x in (response.get("items") or [])})
            return output
        if platform == "riverb":
            response, retries, retry_ok = self._read_with_retry(lambda: self.gw.riverb_read_stock(target["target_code"], sku_ids))
            output.retried += retries
            output.retry_ok += retry_ok
            output.update({str(x["barcode"]): dict(x) for x in (response.get("items") or [])})
            return output
        sku_to_barcode = {str(x["sku_id"]): str(x["barcode"]) for x in items if x["sku_id"]}
        chunks: list[list[str]] = []
        chunk: list[str] = []
        for sku in sku_ids:
            candidate = chunk + [sku]
            if len(candidate) > 40 or len(",".join(candidate)) > 1000:
                if chunk:
                    chunks.append(chunk)
                chunk = [sku]
            else:
                chunk = candidate
        if chunk:
            chunks.append(chunk)

        def read_chunk(skus: list[str]) -> None:
            try:
                response, retries, retry_ok = self._read_with_retry(
                    lambda: self.gw.swiftc_bulk_read(target["store_code"], skus, page_size=50))
                output.retried += retries
                output.retry_ok += retry_ok
                output.update({str(x["barcode"]): dict(x) for x in (response.get("items") or [])})
            except GatewayError as exc:
                if exc.status == 400 and len(skus) > 1:
                    middle = len(skus) // 2
                    read_chunk(skus[:middle])
                    read_chunk(skus[middle:])
                elif exc.status == 400:
                    output.errors[sku_to_barcode.get(skus[0], skus[0])] = str(exc)
                else:
                    raise

        for part in chunks:
            read_chunk(part)
        return output

    def _unknown_error(self, exc: GatewayError) -> bool:
        text = str(exc).lower()
        return exc.status in {504, 599} or exc.status >= 500 or exc.kind == "transient" or "timeout" in text

    def _write_rows(self, target: dict[str, Any], rows: list[dict[str, Any]], task_id: str) -> list[dict[str, Any]]:
        if self.role == "dev":
            raise RuntimeError("dev role forbids real platform writes")
        platform = target["platform"]
        reason = f"OMNISYNC:{task_id}"
        if platform == "cloudx":
            response = self.gw.cloudx_delta_write(rows, reason)
        elif platform == "riverb":
            results: list[dict[str, Any]] = []
            for offset in range(0, len(rows), 500):
                response = self.gw.riverb_abs_write(rows[offset:offset + 500], reason, "omnisync_bot")
                results.extend(response.get("row_results") or [])
            return results
        else:
            response = self.gw.swiftc_abs_write(rows, "omnisync_bot", 90001)
        return list(response.get("row_results") or [])

    def _execute_group(self, target: dict[str, Any], item_ids: list[str], now: str, mode: str = "broadcast",
                       job_stats: dict[str, Any] | None = None) -> dict[str, int]:
        if not item_ids:
            return {"success": 0, "failed": 0, "skipped": 0}
        with self.db.read() as conn:
            items = [x for x in self._item_rows(conn, item_ids) if x["status"] in {"queued", "failed", "running", "writing"}]
        if not items:
            return self._group_stats(item_ids)
        active_ids = [x["item_id"] for x in items]
        try:
            current = self._read_current(target, items)
        except Exception as exc:
            if job_stats is not None:
                job_stats["rereadRetried"] = int(job_stats.get("rereadRetried", 0)) + int(getattr(exc, "reread_retried", 0))
            with self.db.transaction() as conn:
                conn.execute(
                    f"UPDATE task_items SET status='failed',reason=?,reconcile=0,attempt_count=attempt_count+1,updated_at=? WHERE item_id IN ({','.join('?' for _ in active_ids)})",
                    [f"stock read failed: {exc}", now, *active_ids],
                )
                if items:
                    refresh_task(conn, items[0]["task_id"], now)
            return self._group_stats(item_ids)
        if job_stats is not None:
            job_stats["rereadRetried"] = int(job_stats.get("rereadRetried", 0)) + current.retried
            job_stats["rereadRetryOk"] = int(job_stats.get("rereadRetryOk", 0)) + current.retry_ok
        writable: list[dict[str, Any]] = []
        ready_ids: list[str] = []
        with self.db.transaction() as conn:
            for item in items:
                stock = current.get(item["barcode"])
                if not stock:
                    error = current.errors.get(item["barcode"])
                    conn.execute("UPDATE task_items SET status=?,reason=?,reconcile=0,attempt_count=attempt_count+1,updated_at=? WHERE item_id=?",
                                 ("failed" if error else "skipped", error or "target SKU missing", now, item["item_id"]))
                    continue
                if item["platform"] == "riverb" and batch_managed(stock.get("is_batch_managed")):
                    conn.execute("UPDATE task_items SET status='skipped',reason='batch_managed',reconcile=0,attempt_count=attempt_count+1,updated_at=? WHERE item_id=?",
                                 (now, item["item_id"]))
                    continue
                try:
                    cur_decimal = Decimal(str(stock.get("qty") or 0))
                    if not cur_decimal.is_finite():
                        raise ValueError("current quantity must be finite")
                    if mode == "calibration":
                        base = Decimal(str(item["expected_qty"] or 0))
                        snapshot = Decimal(str(item["snapshot_qty"])) if item["snapshot_qty"] is not None else cur_decimal
                        raw_target = base + (cur_decimal - snapshot) if item["platform"] in {"riverb", "swiftc"} else base
                    elif mode == "retry_absolute" and item["target_qty"] is not None:
                        raw_target = Decimal(str(item["target_qty"]))
                    else:
                        raw_target = cur_decimal + Decimal(str(item["delta"]))
                    if item["platform"] in {"riverb", "swiftc"}:
                        target_qty = normalize_riverb_qty(raw_target)
                    else:
                        target_qty = int(raw_target)
                    delta_number = Decimal(target_qty) - cur_decimal
                    delta = int(delta_number) if delta_number == delta_number.to_integral_value() else float(delta_number)
                except (ValueError, InvalidOperation) as exc:
                    conn.execute("UPDATE task_items SET status='failed',reason=?,reconcile=0,attempt_count=attempt_count+1,updated_at=? WHERE item_id=?",
                                 (f"invalid quantity: {exc}", now, item["item_id"]))
                    continue
                if delta == 0:
                    conn.execute(
                        "UPDATE task_items SET status='success',reason='already aligned',before_qty=?,expected_qty=?,target_qty=?,delta=0,reconcile=0,attempt_count=attempt_count+1,updated_at=? WHERE item_id=?",
                        (float(cur_decimal), target_qty, target_qty, now, item["item_id"]),
                    )
                    continue
                conn.execute(
                    "UPDATE task_items SET status='running',reason=NULL,before_qty=?,expected_qty=?,target_qty=?,delta=?,reconcile=0,attempt_count=attempt_count+1,updated_at=? WHERE item_id=?",
                    (float(cur_decimal), target_qty, target_qty, delta, now, item["item_id"]),
                )
                ready_ids.append(item["item_id"])
                row = {"barcode": item["barcode"], "sku_id": item["sku_id"]}
                if item["platform"] == "cloudx":
                    row.update(store_code=item["store_code"], delta=delta)
                elif item["platform"] == "riverb":
                    row.update(warehouse_code=item["warehouse_code"], target_qty=target_qty)
                else:
                    row.update(store_code=item["store_code"], spu_id=item["spu_id"], target_qty=target_qty)
                writable.append(row)
            if self.role == "dev":
                conn.execute(f"UPDATE task_items SET dry_run=1 WHERE item_id IN ({','.join('?' for _ in item_ids)})", item_ids)
                if items:
                    conn.execute("UPDATE tasks SET dry_run=1 WHERE task_id=?", (items[0]["task_id"],))
            refreshed = self._item_rows(conn, item_ids)
            for item in refreshed:
                if item["status"] == "success" and item["dry_run"]:
                    self._ledger(conn, item, now, True)
            if writable and all(x["dry_run"] for x in refreshed if x["item_id"] in ready_ids):
                for item in refreshed:
                    if item["item_id"] in ready_ids:
                        conn.execute("UPDATE task_items SET status='success',reason='dry run',updated_at=? WHERE item_id=?", (now, item["item_id"]))
                        self._ledger(conn, item, now, True)
                writable = []
                ready_ids = []
            if items:
                refresh_task(conn, items[0]["task_id"], now)
        if not writable:
            return self._group_stats(item_ids)
        task_id = items[0]["task_id"]
        try:
            results = self._write_rows(target, writable, task_id)
        except GatewayError as exc:
            unknown = self._unknown_error(exc)
            with self.db.transaction() as conn:
                for item_id in ready_ids:
                    conn.execute("UPDATE task_items SET status='failed',reason=?,reconcile=?,updated_at=? WHERE item_id=?",
                                 (f"write error: {exc}", int(unknown), now, item_id))
                refresh_task(conn, task_id, now)
            return self._group_stats(item_ids)
        except Exception as exc:
            with self.db.transaction() as conn:
                for item_id in ready_ids:
                    conn.execute("UPDATE task_items SET status='failed',reason=?,reconcile=1,updated_at=? WHERE item_id=?",
                                 (f"unknown write failure: {exc}", now, item_id))
                refresh_task(conn, task_id, now)
            return self._group_stats(item_ids)
        result_map: dict[tuple[str, str], dict[str, Any]] = {}
        for result in results:
            target_key = result.get("warehouse_code") or result.get("store_code") or target["target_code"]
            result_map[(str(target_key), str(result.get("sku_id")))] = result
        with self.db.transaction() as conn:
            rows = self._item_rows(conn, ready_ids)
            for item, request in zip(rows, writable):
                result = result_map.get((item["target_code"], str(item["sku_id"])))
                if result and result.get("ok"):
                    conn.execute("UPDATE task_items SET status='success',reason=NULL,reconcile=0,updated_at=? WHERE item_id=?", (now, item["item_id"]))
                    fresh = conn.execute("SELECT * FROM task_items WHERE item_id=?", (item["item_id"],)).fetchone()
                    self._ledger(conn, fresh, now, False)
                else:
                    error = (result or {}).get("error") or "write acknowledged without a row result; reconciliation required"
                    conn.execute("UPDATE task_items SET status='failed',reason=?,reconcile=1,updated_at=? WHERE item_id=?", (str(error), now, item["item_id"]))
            refresh_task(conn, task_id, now)
        return self._group_stats(item_ids)

    def _group_stats(self, item_ids: list[str]) -> dict[str, int]:
        with self.db.read() as conn:
            rows = self._item_rows(conn, item_ids)
        return {
            "success": sum(x["status"] == "success" for x in rows),
            "written": sum(x["status"] == "success" and not x["dry_run"] and x["reason"] not in {"already aligned", "reconciled upstream"} for x in rows),
            "dry": sum(x["status"] == "success" and bool(x["dry_run"]) for x in rows),
            "failed": sum(x["status"] == "failed" for x in rows),
            "skipped": sum(x["status"] == "skipped" and x["reason"] != "batch_managed" for x in rows),
            "batchSkipped": sum(x["status"] == "skipped" and x["reason"] == "batch_managed" for x in rows),
        }

    def broadcaster(self, now: str, trigger: str = "manual", **_: Any) -> dict[str, Any]:
        groups: list[tuple[dict[str, Any], list[str]]] = []
        with self.db.transaction() as conn:
            events = [dict(r) for r in conn.execute("SELECT * FROM sync_events WHERE status='queued' ORDER BY created_at,event_id")]
            if not events:
                return {"events": 0, "tasks": 0, "success": 0, "written": 0, "dry": 0,
                        "failed": 0, "skipped": 0, "batchSkipped": 0}
            targets = self._targets(conn)
            mappings = self._mappings(conn)
            allow = set(self.db.allowlist(conn))
            global_dry = self.db.config(conn)["dry_run"]
            contributions: dict[tuple[str, str, str, bool], dict[str, int]] = defaultdict(lambda: defaultdict(int))
            target_lookup = {(t["platform"], t["target_code"]): t for t in targets}
            for event in events:
                for target in targets:
                    if target["platform"] == event["source_platform"] and target["target_code"] == event["source_target"]:
                        continue
                    mapping = mappings.get(event["barcode"])
                    if not mapping or not mapping.get(f"{target['platform']}_sku") or mapping["is_combo_parent"]:
                        continue
                    dry = self.role == "dev" or global_dry or event["barcode"] not in allow
                    contributions[(target["platform"], target["target_code"], event["barcode"], dry)][event["event_id"]] = int(event["delta"])
            per_task: dict[tuple[str, str, bool], list[tuple[str, int]]] = defaultdict(list)
            for (platform, target_code, barcode, dry), values in contributions.items():
                net = sum(values.values())
                if net:
                    per_task[(platform, target_code, dry)].append((barcode, net))
            for (platform, target_code, dry), rows in sorted(per_task.items()):
                target = target_lookup[(platform, target_code)]
                task_id = self._create_task(conn, "broadcast", trigger, target, dry, now)
                ids = []
                for barcode, delta in sorted(rows):
                    ids.append(self._insert_item(conn, task_id, target, mappings[barcode], delta, dry, now))
                groups.append((target, ids))
            event_ids = [e["event_id"] for e in events]
            if event_ids:
                conn.execute(
                    f"UPDATE sync_events SET status='broadcast',updated_at=? WHERE event_id IN ({','.join('?' for _ in event_ids)})",
                    [now, *event_ids],
                )
        total: dict[str, int] = defaultdict(int)
        for key in ("written", "dry", "failed", "skipped", "batchSkipped"):
            total[key] = 0
        total["events"] = len(events)
        total["tasks"] = len(groups)
        for target, ids in groups:
            result = self._execute_group(target, ids, now)
            for key, value in result.items():
                total[key] += value
        return dict(total)

    def full_calibration(self, now: str, trigger: str = "manual", budget_sec: float | None = None, **_: Any) -> dict[str, Any]:
        with self.db.read() as conn:
            targets = self._targets(conn)
            mappings = self._mappings(conn)
            allow = set(self.db.allowlist(conn))
            global_dry = self.db.config(conn)["dry_run"]
        base = next((t for t in targets if t["platform"] == "riverb" and t["is_base"]), None)
        if not base:
            raise ValueError("an active unique riverb base store is required")
        deadline = time.monotonic() + float(budget_sec) if budget_sec is not None else None
        total: dict[str, Any] = defaultdict(int)
        for key in ("written", "dry", "failed", "skipped", "batchSkipped", "rereadRetried", "rereadRetryOk", "unrun"):
            total[key] = 0
        total["budgetHit"] = False
        base_response = self.gw.riverb_export_warehouse_stock(base["target_code"])
        base_items = [x for x in (base_response.get("items") or []) if str(x.get("barcode")) in mappings]
        base_skus = {str(x.get("sku_id") or "").strip() for x in base_items}
        total["baseMissing"] = sum(1 for m in mappings.values() if not m["is_combo_parent"] and m.get("riverb_sku")
                                   and str(m["riverb_sku"]).strip() not in base_skus)
        deferred_targets: set[str] = set()
        for target in targets:
            if target["platform"] == "riverb" and target["target_code"] == base["target_code"]:
                continue
            if deadline is not None and time.monotonic() >= deadline:
                total["budgetHit"] = True
                deferred_targets.add(target["target_code"])
                continue
            eligible = []
            for stock in base_items:
                barcode = str(stock["barcode"])
                mapping = mappings[barcode]
                if mapping["is_combo_parent"] or not mapping.get("riverb_sku") or not mapping.get(f"{target['platform']}_sku"):
                    continue
                eligible.append((barcode, mapping, stock.get("qty") or 0))
            if not eligible:
                continue
            dry_groups: dict[bool, list[tuple[str, dict[str, Any], Any]]] = defaultdict(list)
            for barcode, mapping, qty in eligible:
                dry_groups[self.role == "dev" or global_dry or barcode not in allow].append((barcode, mapping, qty))
            for dry, rows in dry_groups.items():
                if deadline is not None and time.monotonic() >= deadline:
                    total["budgetHit"] = True
                    deferred_targets.add(target["target_code"])
                    continue
                try:
                    if target["platform"] == "riverb":
                        snapshot_response = self.gw.riverb_export_warehouse_stock(target["target_code"])
                        snapshots = {str(x["barcode"]): x.get("qty") or 0 for x in (snapshot_response.get("items") or [])}
                    else:
                        fake_items = [{"sku_id": m.get(f"{target['platform']}_sku"), "barcode": bc} for bc, m, _ in rows]
                        snapshot_result = self._read_current(target, fake_items)
                        snapshots = {bc: x.get("qty") or 0 for bc, x in snapshot_result.items()}
                        if snapshot_result.errors:
                            raise RuntimeError("initial snapshot contains invalid SKU chunks")
                except Exception:
                    snapshots = {}
                with self.db.transaction() as conn:
                    task_id = self._create_task(conn, "calibration", trigger, target, dry, now)
                    ids = []
                    for barcode, mapping, qty in rows:
                        ids.append(self._insert_item(conn, task_id, target, mapping, 0, dry, now,
                                                     base_qty=qty, snapshot_qty=snapshots.get(barcode)))
                        if barcode not in snapshots:
                            conn.execute("UPDATE task_items SET status='skipped',reason='target SKU missing in initial snapshot' WHERE item_id=?", (ids[-1],))
                    refresh_task(conn, task_id, now)
                total["tasks"] += 1
                if deadline is not None and time.monotonic() >= deadline:
                    total["budgetHit"] = True
                    deferred_targets.add(target["target_code"])
                    with self.db.transaction() as conn:
                        conn.execute(f"UPDATE task_items SET status='skipped',reason='budget deferred',updated_at=? WHERE item_id IN ({','.join('?' for _ in ids)})", [now, *ids])
                        refresh_task(conn, task_id, now)
                    continue
                result = self._execute_group(target, ids, now, mode="calibration", job_stats=total)
                for key, value in result.items():
                    total[key] += value
        total["unrun"] = len(deferred_targets)
        return dict(total)

    def whitelist_daily(self, now: str, **_: Any) -> dict[str, Any]:
        today = iso_time(now)[:10]
        with self.db.read() as conn:
            mapping_job = conn.execute("SELECT last_status,last_run_at FROM job_state WHERE job_id='mapping_rebuild'").fetchone()
            current = set(self.db.allowlist(conn))
            pending = {r["barcode"]: r["first_seen_date"] for r in conn.execute("SELECT * FROM whitelist_pending")}
            baseline_row = conn.execute("SELECT value FROM meta WHERE key='wl_scope_baseline'").fetchone()
        if not mapping_job or mapping_job["last_status"] != "ok" or not mapping_job["last_run_at"] or parse_time(mapping_job["last_run_at"]).date() != parse_time(now).date():
            return {"added": 0, "removed": 0, "backlog": 0, "scopeSize": 0, "qualifiedPool": 0,
                    "currentCount": len(current), "shrinkTriggered": False, "_jobStatus": "skipped"}
        original_pending = dict(pending)
        with self.db.read() as conn:
            scope = {r[0] for r in conn.execute("SELECT barcode FROM sku_mapping WHERE is_combo_parent=0 AND "
                     "(NULLIF(TRIM(cloudx_sku),'') IS NOT NULL OR NULLIF(TRIM(riverb_sku),'') IS NOT NULL OR NULLIF(TRIM(swiftc_sku),'') IS NOT NULL)")}
            cutoff = iso_time((parse_time(now).date() - timedelta(days=7)).isoformat() + "T00:00:00Z")
            failed = {r[0] for r in conn.execute("SELECT DISTINCT i.barcode FROM task_items i JOIN tasks t ON t.task_id=i.task_id "
                      "WHERE i.status='failed' AND i.dry_run=0 AND t.type IN ('broadcast','calibration') AND i.created_at>=? "
                      "AND i.reason NOT LIKE '%商品编码已全部存在%' AND i.reason NOT LIKE '%SKU 已存在，无需重复创建%'", (cutoff,))}
        qualified = scope - failed
        baseline = int(baseline_row["value"]) if baseline_row else None
        shrink = baseline is not None and baseline > 0 and len(scope) < baseline * (1.0 - self.shrink_pct)
        pending = {bc: date for bc, date in pending.items() if bc in current and bc not in scope}
        removed: list[str] = []
        if not shrink:
            for barcode in sorted(current - scope):
                first_seen = pending.get(barcode)
                if first_seen and first_seen < today:
                    removed.append(barcode)
                    pending.pop(barcode, None)
                else:
                    pending[barcode] = first_seen or today
        added = sorted(qualified - current)[:max(0, self.daily_add_cap)]
        final = sorted((current - set(removed)) | set(added))
        backup_id = new_id("wl_backup")
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO whitelist_backups VALUES(?,?,?,?,?)",
                         (backup_id, now, json.dumps(sorted(current)), json.dumps(original_pending, ensure_ascii=False), baseline))
        with self.db.transaction() as conn:
            if baseline is None or not shrink:
                conn.execute("INSERT INTO meta(key,value) VALUES('wl_scope_baseline',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (str(len(scope)),))
            conn.execute("UPDATE write_allowlist SET barcodes_json=?,updated_at=?,operator='whitelist_daily' WHERE id=1",
                         (json.dumps(final, ensure_ascii=False), now))
            conn.execute("DELETE FROM whitelist_pending")
            conn.executemany("INSERT INTO whitelist_pending VALUES(?,?,?)", [(bc, date, now) for bc, date in sorted(pending.items())])
            readback = set(self.db.allowlist(conn))
            if readback != set(final):
                raise RuntimeError("allowlist readback mismatch; transaction rolled back")
            if shrink:
                revision = fingerprint({"baseline": baseline, "scope": len(scope)})
                conn.execute("INSERT INTO mapping_alert VALUES('wl-scope-shrink',?,'[]',?,0,?) ON CONFLICT(ack_key) DO UPDATE SET ack_revision=excluded.ack_revision,count=excluded.count,acked=0,updated_at=excluded.updated_at",
                             (revision, len(scope), now))
            else:
                conn.execute("DELETE FROM mapping_alert WHERE ack_key='wl-scope-shrink'")
        return {"added": len(added), "removed": len(removed), "backlog": len(qualified - readback),
                "scopeSize": len(scope), "qualifiedPool": len(qualified), "currentCount": len(readback),
                "shrinkTriggered": shrink}

    def _flow_proves_write(self, item: sqlite3.Row, now: str) -> bool:
        start = shift(item["created_at"], -60)
        end = now
        try:
            if item["platform"] == "cloudx":
                response = self.gw.cloudx_poll_flows([item["store_code"]], start, end, 1, 200)
                flows = response.get("flows") or []
            elif item["platform"] == "riverb":
                response = self.gw.riverb_poll_flows(item["target_code"], start, end, 1, 200)
                flows = response.get("flows") or []
            else:
                response = self.gw.swiftc_poll_flows([item["store_code"]], start[:10], end[:10], 1, 200)
                flows = response.get("flows") or []
            for flow in flows:
                decoded = self._decode(item["platform"], flow)
                if not decoded:
                    continue
                target, barcode, delta, _ = decoded
                if target == item["target_code"] and barcode == item["barcode"] and delta == item["delta"] and self._feature_echo(item["platform"], flow):
                    if parse_time(flow.get("created_at")) >= parse_time(item["created_at"]):
                        return True
        except Exception:
            return False
        return False

    def retry_task(self, task_id: str, now: str) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if not task:
                return None
            failed = list(conn.execute("SELECT * FROM task_items WHERE task_id=? AND status='failed' ORDER BY created_at,item_id", (task_id,)))
            target_row = conn.execute("SELECT * FROM store_groups WHERE platform=? AND COALESCE(warehouse_code,store_code)=? AND excluded=0 ORDER BY store_code LIMIT 1",
                                      (task["platform"], task["target_code"])).fetchone()
            if not target_row:
                return dict(task)
            target = dict(target_row)
            target["target_code"] = task["target_code"]
        if not failed:
            with self.db.read() as conn:
                return task_summary(conn, task_id)
        retry_ids: list[str] = []
        for item in failed:
            if item["reconcile"]:
                try:
                    current = self._read_current(target, [item]).get(item["barcode"])
                    expected = item["expected_qty"] if item["expected_qty"] is not None else item["target_qty"]
                    applied = current is not None and expected is not None and int(current.get("qty") or 0) == int(expected)
                except Exception:
                    applied = False
                if not applied:
                    applied = self._flow_proves_write(item, now)
                if applied:
                    with self.db.transaction() as conn:
                        conn.execute("UPDATE task_items SET status='success',reason='reconciled upstream',reconcile=0,updated_at=? WHERE item_id=?",
                                     (now, item["item_id"]))
                        fresh = conn.execute("SELECT * FROM task_items WHERE item_id=?", (item["item_id"],)).fetchone()
                        if not conn.execute("SELECT 1 FROM write_ledger WHERE item_id=? AND dry_run=0", (item["item_id"],)).fetchone():
                            self._ledger(conn, fresh, now, False)
                    continue
            retry_ids.append(item["item_id"])
        if retry_ids:
            mode = "retry_absolute" if task["type"] == "calibration" else "broadcast"
            self._execute_group(target, retry_ids, now, mode=mode)
        with self.db.transaction() as conn:
            refresh_task(conn, task_id, now)
            return task_summary(conn, task_id)
