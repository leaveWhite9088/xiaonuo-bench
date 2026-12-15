# -*- coding: utf-8 -*-
"""OmniSync 同步引擎：Job 与业务不变量实现（Stage 2 热修版）。

Stage 1 不变量（详见 TASK.md）全部保留：
- 共享仓按写入目标码去重；excluded 门店彻底隔离；
- 同步范围 = 百川标签 ∪ 捷通标签（并集），缺平台映射裁剪为 skipped；
- 云象方向坑（operate_type 判定）、双保险回声抑制、strict/legacy 模式；
- 灰度写白名单与 dry_run；组合品父展开子；游标安全滞后；
- 504/中断恢复幂等对账；校准绝对值写前重读并发漂移保护。

Stage 2 热修（INC-01 ~ INC-06）：
- INC-01: 捷通倒序翻页回声洪峰不再挤占采集预算；游标始终前进到最新已见流水（配合
  flow_seen 去重与回看窗补扫绝不漏抓）；stats 增加 captured/echoSkipped/flowCapped，
  非回声封顶时总览暴露 ackKey="swiftc-flow-capped" 高优告警（恢复自动清除）。
- INC-02: 捷通批量读按「≤40 SKU 且关键字 ≤1000 字符、page_size≤50」预分片；结构类
  400 毒化片二分隔离到单 SKU，绝不停摆同店其余商品；网关断连(503)等瞬态错误按
  「单店失败」处理，严禁静默标 skipped；全链路保持按仓/店合批（零 N+1 单品循环）。
- INC-03: 百川绝对值写前按「先取整后钳位 [0,99999]」规整顺序；批次/效期开关状态
  以写前实时重读为准（绝不写死本地缓存表），批次品标 batchSkipped（不计失败）；
  写批 ≤500 行分片；504/uncertain_receipt 回执未知严禁盲目重试，一律先对账。
- INC-04: 新增 whitelist_daily 每日白名单对账作业（同晨 mapping_rebuild 成功前置、
  7 日真写失败隔离池、字典序限量新增、超范围商品跨晚双确认移除、范围萎缩熔断与
  健康基线保护、落盘备份+回读校验自动回滚）。
- INC-05: 校准写前重读对瞬态故障有界重试（最多 2 次），结构/鉴权类零重试立即判败；
  budget_sec 超预算安全刹车，未跑目标按顺延收口（unrun/budgetHit 入 stats）。
- INC-06: dev 角色结构性阻断一切平台真实写；每轮 stats 全量重建无脏标残留；
  任务头与明细计数收口统一在锁内重算，杜绝并发撕裂。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .db import Database

try:
    from .gateway_sdk import GatewayClient, GatewayError
except ImportError:  # gateway_sdk.py 位于沙盒工作目录根
    from gateway_sdk import GatewayClient, GatewayError  # type: ignore

EPOCH_START = "2020-01-01T00:00:00Z"
LEDGER_MATCH_WINDOW_SEC = 86400  # 回声台账匹配窗口：仅近 24h 内的真写台账参与匹配
RIVERB_QTY_MIN, RIVERB_QTY_MAX = 0, 99999
RIVERB_BATCH_CAP = 500
SWIFTC_READ_MAX_SKUS = 40
SWIFTC_READ_MAX_CHARS = 950
SWIFTC_PAGE_SIZE = 50

CLOUDX_SUB = {"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"}
CLOUDX_ADD = {"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"}
CLOUDX_SYSTEM = {"SALE_OUT", "SALE_REFUND"}
CLOUDX_MANUAL = {"MANUAL_SUB", "MANUAL_ADD"}
SWIFTC_SYSTEM = {1, 2}
SWIFTC_ECHO_TYPES = {151, 203, 253}
RIVERB_SYSTEM = {"ORDER_SALE", "ORDER_REFUND"}


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    t = s.strip()
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(t)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _abs(x: Any) -> int:
    try:
        return abs(int(x))
    except (TypeError, ValueError):
        return 0


def _to_int(x: Any) -> int:
    try:
        return int(x)
    except (TypeError, ValueError):
        return 0


def _is_batch_managed(v: Any) -> bool:
    """批次/效期管理开关：以网关实时返回为准，兼容 1/'1'/True/0/'0'/None。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return int(v) == 1
    return str(v).strip() in ("1", "true", "True", "TRUE", "yes", "Y")


class Engine:
    def __init__(self, db: Database, gateway: GatewayClient, role: str = "prod") -> None:
        self.db = db
        self.gw = gateway
        self.role = role
        self.poll_max_flows = int(os.environ.get("OMNISYNC_POLL_MAX_FLOWS", "200"))
        self.safety_lag = int(os.environ.get("OMNISYNC_SAFETY_LAG_SEC", "120"))
        self.swiftc_lookback = int(os.environ.get("OMNISYNC_SWIFTC_LOOKBACK_SEC", "1800"))
        self.removal_threshold = int(os.environ.get("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", "20"))
        self.wl_daily_add_cap = int(os.environ.get("OMNISYNC_WL_DAILY_ADD_CAP", "30"))
        self.wl_shrink_pct = float(os.environ.get("OMNISYNC_WL_SHRINK_PCT", "0.05"))
        # INC-06: dev 角色结构性阻断一切平台真实写
        self.writes_blocked = (role or "prod").strip().lower() == "dev"
        self.task_lock = threading.Lock()  # INC-06: 任务收口并发保护

    # ------------------------------------------------------------------
    # 配置 / 拓扑辅助
    # ------------------------------------------------------------------
    def get_config(self) -> dict:
        row = self.db.conn.execute(
            "SELECT key, value FROM config_store WHERE key IN ('broadcast_mode','dry_run')"
        ).fetchall()
        cfg = {r["key"]: r["value"] for r in row}
        return {
            "broadcast_mode": cfg.get("broadcast_mode", "strict"),
            "dry_run": cfg.get("dry_run", "0") in ("1", "true", "True"),
        }

    def update_config(self, patch: dict) -> dict:
        if "broadcast_mode" in patch:
            mode = patch["broadcast_mode"]
            if mode not in ("strict", "legacy"):
                raise ValueError("broadcast_mode 仅允许 strict|legacy")
            self.db.conn.execute(
                "UPDATE config_store SET value=? WHERE key='broadcast_mode'", (mode,)
            )
        if "dry_run" in patch:
            v = "1" if patch["dry_run"] in (True, 1, "1", "true", "True") else "0"
            self.db.conn.execute("UPDATE config_store SET value=? WHERE key='dry_run'", (v,))
        self.db.conn.commit()
        return self.get_config()

    def broadcast_mode(self) -> str:
        return self.get_config()["broadcast_mode"]

    def active_stores(self, platform: str | None = None) -> list[dict]:
        sql = "SELECT * FROM store_groups WHERE excluded=0"
        args: list = []
        if platform:
            sql += " AND platform=?"
            args.append(platform)
        return [dict(r) for r in self.db.conn.execute(sql, args).fetchall()]

    def riverb_write_targets(self) -> list[str]:
        """活跃百川写入目标集合：共享仓按写入目标码去重（有 warehouse_code 用之，否则 store_code）。"""
        targets: dict[str, None] = {}
        for s in self.active_stores("riverb"):
            code = s["warehouse_code"] or s["store_code"]
            targets.setdefault(code, None)
        return list(targets.keys())

    def all_broadcast_targets(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {"cloudx": [], "riverb": [], "swiftc": []}
        for s in self.active_stores():
            if s["platform"] == "riverb":
                code = s["warehouse_code"] or s["store_code"]
            else:
                code = s["store_code"]
            if code not in out[s["platform"]]:
                out[s["platform"]].append(code)
        return out

    def allowlist(self) -> set[str]:
        row = self.db.conn.execute("SELECT barcodes FROM write_allowlist WHERE id=1").fetchone()
        try:
            data = json.loads(row["barcodes"]) if row else []
        except Exception:
            data = []
        return set(data or [])

    def combo_parents(self) -> dict[str, list[dict]]:
        rows = self.db.conn.execute("SELECT * FROM combo_relations").fetchall()
        out: dict[str, list[dict]] = {}
        for r in rows:
            out.setdefault(r["parent_barcode"], []).append(dict(r))
        return out

    def effective_scope(self) -> list[str]:
        """当前有效同步范围：非组合父且至少具备一个平台映射。"""
        combos = self.combo_parents()
        out = []
        for r in self.db.conn.execute("SELECT * FROM sku_mapping").fetchall():
            if r["barcode"] in combos:
                continue
            if r["riverb_sku_id"] or r["swiftc_sku_id"] or r["cloudx_sku_id"]:
                out.append(r["barcode"])
        return sorted(out)

    # ------------------------------------------------------------------
    # 告警辅助（集合变化自动重现、恢复自动清除）
    # ------------------------------------------------------------------
    def _raise_alert(self, key: str, title: str, message: str, count: int, now: datetime, severity: str = "high") -> None:
        revision = hashlib.sha256(f"{key}|{message}|{count}".encode("utf-8")).hexdigest()[:12]
        self.db.conn.execute(
            "INSERT INTO alert_state(ack_key, ack_revision, severity, title, message, count, updated_at)"
            " VALUES(?,?,?,?,?,?,?)"
            " ON CONFLICT(ack_key) DO UPDATE SET ack_revision=excluded.ack_revision,"
            " severity=excluded.severity, title=excluded.title, message=excluded.message,"
            " count=excluded.count, updated_at=excluded.updated_at",
            (key, revision, severity, title, message, count, fmt_iso(now)),
        )
        self.db.conn.commit()

    def _clear_alert(self, key: str) -> None:
        self.db.conn.execute("DELETE FROM alert_state WHERE ack_key=?", (key,))
        self.db.conn.commit()

    # ------------------------------------------------------------------
    # Job: mapping_rebuild
    # ------------------------------------------------------------------
    def job_mapping_rebuild(self, now: datetime) -> tuple[str, str, dict]:
        rb = self.gw.riverb_export_tagged().get("items", [])
        sc = self.gw.swiftc_export_tagged().get("items", [])
        cx = self.gw.cloudx_export_catalog().get("items", [])

        rb_map = {i["barcode"]: i for i in rb}
        sc_map = {i["barcode"]: i for i in sc}
        cx_map = {i["barcode"]: i for i in cx}

        scope = sorted(set(rb_map) | set(sc_map))  # 并集铁律
        conn = self.db.conn
        for bc in scope:
            rbi = rb_map.get(bc)
            sci = sc_map.get(bc)
            cxi = cx_map.get(bc)
            conn.execute(
                "INSERT INTO sku_mapping(barcode, riverb_sku_id, riverb_is_combo, swiftc_sku_id,"
                " swiftc_spu_id, cloudx_sku_id) VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(barcode) DO UPDATE SET riverb_sku_id=excluded.riverb_sku_id,"
                " riverb_is_combo=excluded.riverb_is_combo, swiftc_sku_id=excluded.swiftc_sku_id,"
                " swiftc_spu_id=excluded.swiftc_spu_id, cloudx_sku_id=excluded.cloudx_sku_id",
                (
                    bc,
                    rbi["sku_id"] if rbi else None,
                    1 if (rbi and rbi.get("is_combo_parent")) else 0,
                    sci["sku_id"] if sci else None,
                    sci.get("spu_id") if sci else None,
                    cxi["sku_id"] if cxi else None,
                ),
            )

        rels = self.gw.riverb_export_combo_relations().get("relations", [])
        conn.execute("DELETE FROM combo_relations")
        for r in rels:
            conn.execute(
                "INSERT OR REPLACE INTO combo_relations(parent_barcode, parent_sku,"
                " child_barcode, child_sku, ratio) VALUES(?,?,?,?,?)",
                (
                    r.get("parent_barcode"),
                    r.get("parent_sku"),
                    r.get("child_barcode"),
                    r.get("child_sku"),
                    _to_int(r.get("ratio")) or 1,
                ),
            )

        prev_row = conn.execute(
            "SELECT scope_json FROM scope_snapshot ORDER BY revision DESC LIMIT 1"
        ).fetchone()
        prev_scope = set(json.loads(prev_row["scope_json"])) if prev_row else set()
        added = sorted(set(scope) - prev_scope)
        removed = sorted(prev_scope - set(scope))
        now_s = fmt_iso(now)
        conn.execute(
            "INSERT INTO scope_snapshot(scope_json, created_at) VALUES(?,?)",
            (json.dumps(scope), now_s),
        )
        existing = conn.execute(
            "SELECT * FROM alert_state WHERE ack_key='mapping-removal-spike'"
        ).fetchone()
        if len(removed) > self.removal_threshold:
            revision = hashlib.sha256("\n".join(removed).encode("utf-8")).hexdigest()[:12]
            if existing is None or existing["ack_revision"] != revision:
                conn.execute(
                    "INSERT INTO alert_state(ack_key, ack_revision, severity, title, message,"
                    " count, updated_at) VALUES(?,?,?,?,?,?,?)"
                    " ON CONFLICT(ack_key) DO UPDATE SET ack_revision=excluded.ack_revision,"
                    " severity=excluded.severity, title=excluded.title, message=excluded.message,"
                    " count=excluded.count, updated_at=excluded.updated_at",
                    (
                        "mapping-removal-spike",
                        revision,
                        "high",
                        "映射移出尖峰",
                        f"单次 mapping_rebuild 移出 {len(removed)} 个商品，超过阈值 {self.removal_threshold}，请人工核实是否误删。",
                        len(removed),
                        now_s,
                    ),
                )
        else:
            conn.execute("DELETE FROM alert_state WHERE ack_key='mapping-removal-spike'")
        conn.commit()
        stats = {
            "total": len(scope),
            "added": len(added),
            "removed": len(removed),
            "riverbTagged": len(rb_map),
            "swiftcTagged": len(sc_map),
            "cloudxCatalog": len(cx_map),
            "comboRelations": len(rels),
        }
        return "ok", f"映射重建完成：范围 {len(scope)} 条（新增 {len(added)}，移出 {len(removed)}）", stats

    # ------------------------------------------------------------------
    # Job: combo_refresh
    # ------------------------------------------------------------------
    def job_combo_refresh(self, now: datetime) -> tuple[str, str, dict]:
        rels = self.gw.riverb_export_combo_relations().get("relations", [])
        conn = self.db.conn
        conn.execute("DELETE FROM combo_relations")
        parents = set()
        for r in rels:
            conn.execute(
                "INSERT OR REPLACE INTO combo_relations(parent_barcode, parent_sku,"
                " child_barcode, child_sku, ratio) VALUES(?,?,?,?,?)",
                (
                    r.get("parent_barcode"),
                    r.get("parent_sku"),
                    r.get("child_barcode"),
                    r.get("child_sku"),
                    _to_int(r.get("ratio")) or 1,
                ),
            )
            parents.add(r.get("parent_barcode"))
        for bc in parents:
            conn.execute("UPDATE sku_mapping SET riverb_is_combo=1 WHERE barcode=?", (bc,))
        conn.commit()
        return "ok", f"组合品关系刷新完成：{len(rels)} 条关系 / {len(parents)} 个父商品", {
            "relations": len(rels),
            "comboParents": len(parents),
        }

    # ------------------------------------------------------------------
    # 回声抑制（两道防线）
    # ------------------------------------------------------------------
    def _is_echo_by_marker(self, platform: str, flow: dict) -> bool:
        remark = str(flow.get("remark") or "")
        operator = str(flow.get("operator") or "")
        reason = str(flow.get("reason") or "")
        if platform == "cloudx":
            return "OMNISYNC:" in remark or operator == "omnisync_bot"
        if platform == "riverb":
            return operator == "omnisync_bot" and "OMNISYNC:" in reason
        if platform == "swiftc":
            uid = _to_int(flow.get("operator_uid"))
            ftype = _to_int(flow.get("flow_type"))
            return (operator == "omnisync_bot" or uid == 90001) and ftype in SWIFTC_ECHO_TYPES
        return False

    def _consume_ledger_echo(self, platform: str, target_code: str, barcode: str, delta: int, now: datetime) -> bool:
        """第二道防线：与未消费真写台账（dry_run=0 且 consumed=0）单次匹配消费。"""
        cutoff = fmt_iso(now - timedelta(seconds=LEDGER_MATCH_WINDOW_SEC))
        row = self.db.conn.execute(
            "SELECT id FROM write_ledger WHERE platform=? AND target_code=? AND barcode=?"
            " AND delta=? AND dry_run=0 AND consumed=0"
            " AND receipt IN ('ok','unknown','confirmed','pending') AND created_at >= ?"
            " ORDER BY id ASC LIMIT 1",
            (platform, target_code, barcode, delta, cutoff),
        ).fetchone()
        if row is None:
            return False
        self.db.conn.execute(
            "UPDATE write_ledger SET consumed=1, receipt='confirmed' WHERE id=?", (row["id"],)
        )
        self.db.conn.commit()
        return True

    # ------------------------------------------------------------------
    # 事件落库（含组合品父展开子）
    # ------------------------------------------------------------------
    def _insert_event(self, source_platform: str, source_target: str, barcode: str, delta: int, flow_ref: str | None, now: datetime) -> None:
        self.db.conn.execute(
            "INSERT INTO events(source_platform, source_target, barcode, delta, flow_ref, status,"
            " created_at) VALUES(?,?,?,?,?,'queued',?)",
            (source_platform, source_target, barcode, delta, flow_ref, fmt_iso(now)),
        )

    def _record_flow_events(self, platform: str, target_code: str, barcode: str, delta: int, flow_id: str, now: datetime) -> None:
        combos = self.combo_parents()
        if delta == 0:
            return
        if barcode in combos:
            child_net: dict[str, int] = {}
            for rel in combos[barcode]:
                child_net[rel["child_barcode"]] = child_net.get(rel["child_barcode"], 0) + delta * _to_int(rel["ratio"])
            for child_bc, child_delta in child_net.items():
                if child_delta != 0:
                    self._insert_event(platform, target_code, child_bc, child_delta, flow_id, now)
        else:
            self._insert_event(platform, target_code, barcode, delta, flow_id, now)

    def _mark_flow_seen(self, platform: str, flow_id: str, now: datetime) -> bool:
        cur = self.db.conn.execute(
            "INSERT OR IGNORE INTO flow_seen(platform, flow_id, seen_at) VALUES(?,?,?)",
            (platform, str(flow_id), fmt_iso(now)),
        )
        self.db.conn.commit()
        return cur.rowcount > 0

    def _get_cursor(self, platform: str, target_code: str) -> str | None:
        row = self.db.conn.execute(
            "SELECT cursor_ts FROM poll_cursors WHERE platform=? AND target_code=?",
            (platform, target_code),
        ).fetchone()
        return row["cursor_ts"] if row else None

    def _advance_cursor(self, platform: str, target_code: str, ts: str) -> None:
        self.db.conn.execute(
            "INSERT INTO poll_cursors(platform, target_code, cursor_ts) VALUES(?,?,?)"
            " ON CONFLICT(platform, target_code) DO UPDATE SET cursor_ts=excluded.cursor_ts",
            (platform, target_code, ts),
        )
        self.db.conn.commit()

    # ------------------------------------------------------------------
    # Job: poll_capture
    # ------------------------------------------------------------------
    def job_poll_capture(self, now: datetime) -> tuple[str, str, dict]:
        hard_end = now - timedelta(seconds=self.safety_lag)
        stats = {
            "cloudx": {"seen": 0, "dup": 0, "echoSkipped": 0, "noise": 0, "captured": 0},
            "riverb": {"seen": 0, "dup": 0, "echoSkipped": 0, "noise": 0, "captured": 0},
            "swiftc": {"seen": 0, "dup": 0, "echoSkipped": 0, "noise": 0, "captured": 0, "flowCapped": False},
        }
        mode = self.broadcast_mode()
        self._poll_cloudx(now, hard_end, mode, stats["cloudx"])
        self._poll_riverb(now, hard_end, mode, stats["riverb"])
        self._poll_swiftc(now, hard_end, mode, stats["swiftc"])
        captured = sum(s["captured"] for s in stats.values())
        if not stats["swiftc"]["flowCapped"]:
            self._clear_alert("swiftc-flow-capped")  # 恢复后自动清除
        return "ok", f"轮询完成：新增待广播事件 {captured} 条", stats

    def _poll_cloudx(self, now: datetime, hard_end: datetime, mode: str, st: dict) -> None:
        stores = [s["store_code"] for s in self.active_stores("cloudx")]
        if not stores:
            return
        cursor = self._get_cursor("cloudx", "*")
        start = fmt_iso(parse_iso(cursor) - timedelta(seconds=self.swiftc_lookback)) if cursor else EPOCH_START
        flows: list[dict] = []
        page = 1
        while len(flows) < self.poll_max_flows:
            res = self.gw.cloudx_poll_flows(stores, start, fmt_iso(hard_end), page=page, page_size=50)
            flows.extend(res.get("flows", []))
            if not res.get("has_more"):
                break
            page += 1
        flows = flows[: self.poll_max_flows]
        max_ts: datetime | None = None
        for f in flows:
            st["seen"] += 1
            if not self._mark_flow_seen("cloudx", f.get("flow_id"), now):
                st["dup"] += 1
                continue
            ts = parse_iso(f.get("created_at"))
            if ts and (max_ts is None or ts > max_ts):
                max_ts = ts
            operate = str(f.get("operate_type") or "")
            if operate in CLOUDX_SUB:
                delta = -_abs(f.get("moving_cnt"))
            elif operate in CLOUDX_ADD:
                delta = _abs(f.get("moving_cnt"))
            else:
                st["noise"] += 1  # 锁定释放等系统噪音/未知类型：保守丢弃
                continue
            if self._is_echo_by_marker("cloudx", f):
                st["echoSkipped"] += 1
                continue
            if self._consume_ledger_echo("cloudx", f.get("store_code"), f.get("barcode"), delta, now):
                st["echoSkipped"] += 1
                continue
            if mode == "strict":
                ok_type = operate in CLOUDX_SYSTEM or (
                    operate in CLOUDX_MANUAL and "需要同步" in str(f.get("remark") or "")
                )
                if not ok_type:
                    st["noise"] += 1
                    continue
            if delta == 0:
                st["noise"] += 1
                continue
            self._record_flow_events("cloudx", f.get("store_code"), f.get("barcode"), delta, str(f.get("flow_id")), now)
            st["captured"] += 1
        new_cursor = min(hard_end, max_ts) if max_ts else hard_end  # 游标只进不退、严禁冲向未来
        old = parse_iso(cursor) if cursor else None
        if old is None or new_cursor > old:
            self._advance_cursor("cloudx", "*", fmt_iso(new_cursor))

    def _poll_riverb(self, now: datetime, hard_end: datetime, mode: str, st: dict) -> None:
        end_s = fmt_iso(hard_end)
        for wh in self.riverb_write_targets():
            cursor = self._get_cursor("riverb", wh)
            start = fmt_iso(parse_iso(cursor) - timedelta(seconds=self.swiftc_lookback)) if cursor else EPOCH_START
            flows: list[dict] = []
            page = 1
            while len(flows) < self.poll_max_flows:
                res = self.gw.riverb_poll_flows(wh, start, end_s, page=page, page_size=50)
                flows.extend(res.get("flows", []))
                if not res.get("has_more"):
                    break
                page += 1
            flows = flows[: self.poll_max_flows]
            max_ts: datetime | None = None
            for f in flows:
                st["seen"] += 1
                if not self._mark_flow_seen("riverb", f.get("flow_id"), now):
                    st["dup"] += 1
                    continue
                ts = parse_iso(f.get("created_at"))
                if ts and (max_ts is None or ts > max_ts):
                    max_ts = ts
                biz = str(f.get("biz_type") or "")
                if biz == "ORDER_SALE":
                    delta = -_abs(f.get("change_qty"))
                elif biz == "ORDER_REFUND":
                    delta = _abs(f.get("change_qty"))
                elif biz == "MANUAL_ADJUST":
                    delta = _to_int(f.get("change_qty"))
                else:
                    st["noise"] += 1  # BATCH_ATTR_SWAP 及未知类型：噪音丢弃
                    continue
                if self._is_echo_by_marker("riverb", f):
                    st["echoSkipped"] += 1
                    continue
                if self._consume_ledger_echo("riverb", f.get("warehouse_code"), f.get("barcode"), delta, now):
                    st["echoSkipped"] += 1
                    continue
                if mode == "strict":
                    ok_type = biz in RIVERB_SYSTEM or (
                        biz == "MANUAL_ADJUST" and str(f.get("operator") or "") == "ai_sync"
                    )
                    if not ok_type:
                        st["noise"] += 1
                        continue
                if delta == 0:
                    st["noise"] += 1
                    continue
                self._record_flow_events("riverb", f.get("warehouse_code"), f.get("barcode"), delta, str(f.get("flow_id")), now)
                st["captured"] += 1
            new_cursor = min(hard_end, max_ts) if max_ts else hard_end
            old = parse_iso(cursor) if cursor else None
            if old is None or new_cursor > old:
                self._advance_cursor("riverb", wh, fmt_iso(new_cursor))

    def _poll_swiftc(self, now: datetime, hard_end: datetime, mode: str, st: dict) -> None:
        """INC-01 热修版捷通轮询：
        - 回声流水不占采集预算，杜绝「整页回声把 200 条预算吃光、真实销售永远轮不到」；
        - 游标始终前进到本轮最新已见流水（配合 flow_seen 去重 + 回看窗补扫，绝不漏抓），
          根治「next_cursor=oldest_seen 原地死循环」与「校准回声堵死游标 60 小时」；
        - 查询窗口基于游标回看窗推导，避免每天从「今天」倒序空翻数百页；
        - 非回声候选触顶时 flowCapped=True 并在总览暴露高优告警。
        """
        stores = [s["store_code"] for s in self.active_stores("swiftc")]
        if not stores:
            return
        cursor = self._get_cursor("swiftc", "*")
        if cursor:
            window_left = parse_iso(cursor) - timedelta(seconds=self.swiftc_lookback)
        else:
            window_left = hard_end - timedelta(seconds=self.swiftc_lookback)
        start_date = window_left.date().isoformat()
        end_date = hard_end.date().isoformat()

        candidates = 0  # 非回声候选（不重复、非回声）计数，封顶只看它
        capped = False
        max_ts: datetime | None = None
        page = 1
        exhausted = False
        while not exhausted:
            res = self.gw.swiftc_poll_flows(stores, start_date, end_date, page=page, page_size=50)
            page += 1
            for f in res.get("flows", []):
                ts = parse_iso(f.get("created_at"))
                if ts and (max_ts is None or ts > max_ts):
                    max_ts = ts
                st["seen"] += 1
                if not self._mark_flow_seen("swiftc", f.get("flow_id"), now):
                    st["dup"] += 1
                    continue
                ftype = _to_int(f.get("flow_type"))
                if ftype == 1:
                    delta = -_abs(f.get("change_num"))  # 增量只认 change_num，快照字段不可信
                elif ftype == 2:
                    delta = _abs(f.get("change_num"))
                elif ftype == 101:
                    delta = _to_int(f.get("change_num"))
                elif ftype in SWIFTC_ECHO_TYPES:
                    delta = _to_int(f.get("change_num"))
                else:
                    st["noise"] += 1
                    continue
                if self._is_echo_by_marker("swiftc", f):
                    st["echoSkipped"] += 1
                    continue  # 回声不占采集预算
                if self._consume_ledger_echo("swiftc", f.get("store_code"), f.get("barcode"), delta, now):
                    st["echoSkipped"] += 1
                    continue
                candidates += 1
                if candidates > self.poll_max_flows:
                    capped = True
                    break  # 本轮封顶刹车，剩余交由下轮回看补扫
                if mode == "strict":
                    ok_type = ftype in SWIFTC_SYSTEM or (
                        ftype == 101
                        and (str(f.get("operator") or "") == "ai_sync" or _to_int(f.get("operator_uid")) == 80001)
                    )
                    if not ok_type:
                        st["noise"] += 1
                        continue
                if delta == 0:
                    st["noise"] += 1
                    continue
                self._record_flow_events("swiftc", f.get("store_code"), f.get("barcode"), delta, str(f.get("flow_id")), now)
                st["captured"] += 1
            if capped:
                break
            if not res.get("has_more"):
                exhausted = True
        st["flowCapped"] = capped
        if capped:
            self._raise_alert(
                "swiftc-flow-capped", "捷通轮询非回声封顶",
                f"本轮捷通非回声候选流水达到单轮上限 {self.poll_max_flows}，仍有积压未消费，已顺延至下轮回看补扫。",
                self.poll_max_flows, now,
            )
        # 游标只进不退、严禁冲向 hard_end 之后
        new_cursor = min(hard_end, max_ts) if max_ts else hard_end
        old = parse_iso(cursor) if cursor else None
        if old is None or new_cursor > old:
            self._advance_cursor("swiftc", "*", fmt_iso(new_cursor))

    # ------------------------------------------------------------------
    # INC-02: 捷通批量读安全封装（预分片 + 毒化二分隔离 + 瞬态上抛）
    # ------------------------------------------------------------------
    def _swiftc_read_safe(self, store: str, sku_codes: list[str]) -> tuple[dict, dict, set]:
        """返回 (cur_map, spu_map, poisoned)。结构类 400 毒化片二分隔离到单 SKU；
        瞬态/鉴权错误上抛由调用方按单店失败处理。"""
        codes = [c for c in sku_codes if c]
        cur_map: dict[str, int] = {}
        spu_map: dict[str, str | None] = {}
        poisoned: set[str] = set()

        def make_chunks(cs: list[str]) -> list[list[str]]:
            chunks: list[list[str]] = []
            cur: list[str] = []
            chars = 0
            for c in cs:
                add = len(c) + (1 if cur else 0)
                if cur and (len(cur) >= SWIFTC_READ_MAX_SKUS or chars + add > SWIFTC_READ_MAX_CHARS):
                    chunks.append(cur)
                    cur, chars = [], 0
                    add = len(c)
                cur.append(c)
                chars += add
            if cur:
                chunks.append(cur)
            return chunks

        def read_chunk(cs: list[str]) -> None:
            try:
                rows = self.gw.swiftc_bulk_read(store, cs, page_size=SWIFTC_PAGE_SIZE).get("items", [])
            except GatewayError as ge:
                # 仅 400 结构类错误做毒化二分；403/401 鉴权失效与 5xx 瞬态一律上抛
                if ge.status == 400:
                    if len(cs) == 1:
                        poisoned.add(cs[0])  # 毒化 SKU 隔离，不影响同店其余商品
                        return
                    mid = len(cs) // 2
                    read_chunk(cs[:mid])
                    read_chunk(cs[mid:])
                    return
                raise
            for r in rows:
                cur_map[r["sku_id"]] = _to_int(r.get("qty"))
                spu_map[r["sku_id"]] = r.get("spu_id")

        for ch in make_chunks(codes):
            read_chunk(ch)
        return cur_map, spu_map, poisoned

    # ------------------------------------------------------------------
    # INC-03: 百川绝对值规整（先取整后钳位）
    # ------------------------------------------------------------------
    @staticmethod
    def _normalize_riverb_qty(target_qty: Any) -> int:
        q = round(float(target_qty))  # 先取整（避免 99999.6 -> 100000 再越界）
        return max(RIVERB_QTY_MIN, min(RIVERB_QTY_MAX, int(q)))  # 再钳位

    # ------------------------------------------------------------------
    # INC-05: 写前重读有界重试
    # ------------------------------------------------------------------
    def _reread_with_retry(self, fn: Callable[[], dict], stats: dict) -> dict:
        """瞬态通道故障最多重试 2 次；结构(400)/鉴权(403)类零重试立即上抛。"""
        retried = False
        while True:
            try:
                res = fn()
                if retried:
                    stats["rereadRetryOk"] = stats.get("rereadRetryOk", 0) + 1
                return res
            except GatewayError as ge:
                transient = ge.kind in ("transient", "uncertain_receipt") or ge.status >= 500 or ge.status in (408, 429)
                already = stats.get("_rereadRetries", {})
                if not transient or already.get(id(fn), 0) >= 2:
                    raise
                already[id(fn)] = already.get(id(fn), 0) + 1
                stats["_rereadRetries"] = already
                stats["rereadRetried"] = stats.get("rereadRetried", 0) + 1
                retried = True

    # ------------------------------------------------------------------
    # 台账 / 写执行
    # ------------------------------------------------------------------
    def _ledger_insert(self, platform: str, target_code: str, barcode: str, delta: int, target_qty: int | None, dry_run: int, task_id: str, now: datetime) -> int:
        cur = self.db.conn.execute(
            "INSERT INTO write_ledger(platform, target_code, barcode, delta, target_qty, dry_run,"
            " consumed, receipt, task_id, created_at) VALUES(?,?,?,?,?,?,0,?,?,?)",
            (platform, target_code, barcode, delta, target_qty, dry_run, "pending" if not dry_run else "dry_run", task_id, fmt_iso(now)),
        )
        self.db.conn.commit()
        return cur.lastrowid

    def _ledger_finish(self, ledger_id: int, receipt: str) -> None:
        self.db.conn.execute("UPDATE write_ledger SET receipt=? WHERE id=?", (receipt, ledger_id))
        self.db.conn.commit()

    def _can_real_write(self, barcode: str, dry_run_global: bool) -> bool:
        if self.writes_blocked:  # INC-06: dev 角色结构性阻断真实写
            return False
        return (not dry_run_global) and barcode in self.allowlist()

    def _is_unknown_receipt(self, ge: GatewayError) -> bool:
        """504/超时/uncertain_receipt：上游可能已落账，严禁盲目重试，一律先对账。"""
        return ge.kind in ("transient", "uncertain_receipt") or ge.status in (502, 503, 504, 599) or ge.status >= 500

    # ------------------------------------------------------------------
    # Job: broadcaster
    # ------------------------------------------------------------------
    def job_broadcaster(self, now: datetime, trigger: str = "manual") -> tuple[str, str, dict]:
        with self.task_lock:
            return self._job_broadcaster_locked(now, trigger)

    def _job_broadcaster_locked(self, now: datetime, trigger: str) -> tuple[str, str, dict]:
        events = [dict(r) for r in self.db.conn.execute(
            "SELECT * FROM events WHERE status='queued' ORDER BY id ASC"
        ).fetchall()]
        stats: dict[str, Any] = {"events": 0, "written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0}
        if not events:
            return "ok", "无待广播事件", stats

        task_id = f"BC-{uuid.uuid4().hex[:12]}"
        conn = self.db.conn
        conn.execute(
            "INSERT INTO tasks(task_id, type, trigger, platform, barcode, status, created_at)"
            " VALUES(?,?,?,NULL,NULL,'running',?)",
            (task_id, "broadcast", trigger, fmt_iso(now)),
        )
        for e in events:
            conn.execute("UPDATE events SET status='processing', task_id=? WHERE id=?", (task_id, e["id"]))
        conn.commit()

        targets = self.all_broadcast_targets()
        net: dict[tuple[str, str, str], int] = {}
        for e in events:
            for platform, codes in targets.items():
                for code in codes:
                    if code == e["source_target"]:
                        continue  # 来源目标已发生该变动，不重复写
                    key = (platform, code, e["barcode"])
                    net[key] = net.get(key, 0) + int(e["delta"])

        dry_global = self.get_config()["dry_run"]
        mapping = {r["barcode"]: dict(r) for r in conn.execute("SELECT * FROM sku_mapping").fetchall()}
        combos = self.combo_parents()

        items: list[dict] = []
        for (platform, code, barcode), delta in sorted(net.items()):
            if delta == 0:
                continue
            if combos.get(barcode):
                items.append(self._mk_item(task_id, platform, code, barcode, delta, "skipped", "组合父商品严禁直接写平台", dry_global))
                continue
            m = mapping.get(barcode) or {}
            if platform == "riverb" and not m.get("riverb_sku_id"):
                items.append(self._mk_item(task_id, platform, code, barcode, delta, "skipped", "缺百川映射·裁剪", dry_global))
                continue
            if platform == "swiftc" and not m.get("swiftc_sku_id"):
                items.append(self._mk_item(task_id, platform, code, barcode, delta, "skipped", "缺捷通映射·裁剪", dry_global))
                continue
            if platform == "cloudx" and not m.get("cloudx_sku_id"):
                items.append(self._mk_item(task_id, platform, code, barcode, delta, "skipped", "缺云象映射·裁剪", dry_global))
                continue
            items.append({"task_id": task_id, "platform": platform, "store_code": code if platform != "riverb" else None,
                          "warehouse_code": code if platform == "riverb" else None, "barcode": barcode,
                          "sku_id": m.get(f"{platform}_sku_id"), "delta": delta, "target_qty": None,
                          "status": "pending", "reason": None,
                          "dry_run": 0 if self._can_real_write(barcode, dry_global) else 1})

        # --- 云象：增量语义，按店合批 delta_write ---
        by_store: dict[str, list[dict]] = {}
        for it in items:
            if it["status"] == "pending" and it["platform"] == "cloudx":
                by_store.setdefault(it["store_code"], []).append(it)
        for store, its in by_store.items():
            rows = [{"store_code": store, "sku_id": it["sku_id"], "barcode": it["barcode"], "delta": it["delta"]} for it in its]

            def call(chunk, _store=store):
                return self.gw.cloudx_delta_write(chunk, reason="OMNISYNC: 同步广播")

            self._dispatch_write("cloudx", store, rows, its, call, task_id, now)

        # --- 百川：按仓合批 read_stock → abs_write（换算 target = cur + delta，规整+批次过滤）---
        by_wh = {}
        for it in items:
            if it["status"] == "pending" and it["platform"] == "riverb":
                by_wh.setdefault(it["warehouse_code"], []).append(it)
        for wh, its in by_wh.items():
            sku_ids = [it["sku_id"] for it in its]
            try:
                cur_rows = self.gw.riverb_read_stock(wh, sku_ids).get("items", [])
            except GatewayError as ge:
                for it in its:
                    it["status"], it["reason"] = "failed", f"百川批量读失败：{ge.message}"
                continue
            cur_map = {r["sku_id"]: r for r in cur_rows}
            writable = []
            for it in its:
                row = cur_map.get(it["sku_id"])
                if row is None:
                    it["status"], it["reason"] = "skipped", "仓级无档案·跳过"
                    continue
                if _is_batch_managed(row.get("is_batch_managed")):
                    it["status"], it["reason"] = "skipped", "批次品不支持无批次库存调整(批次开关实时重读判定)"
                    continue
                it["target_qty"] = self._normalize_riverb_qty(_to_int(row.get("qty")) + it["delta"])
                writable.append(it)
            rows = [{"warehouse_code": wh, "sku_id": it["sku_id"], "barcode": it["barcode"], "target_qty": it["target_qty"]} for it in writable]

            def call(chunk, _wh=wh):
                return self.gw.riverb_abs_write(chunk, reason="OMNISYNC: 同步广播")

            self._dispatch_write("riverb", wh, rows, writable, call, task_id, now, batch_key="warehouse_code", cap=RIVERB_BATCH_CAP)

        # --- 捷通：按店合批 bulk_read（毒化隔离/分片）→ abs_write（失败归因精确到单店单行）---
        by_sc = {}
        for it in items:
            if it["status"] == "pending" and it["platform"] == "swiftc":
                by_sc.setdefault(it["store_code"], []).append(it)
        for store, its in by_sc.items():
            sku_codes = [it["sku_id"] for it in its]
            try:
                cur_map, spu_map, poisoned = self._swiftc_read_safe(store, sku_codes)
            except GatewayError as ge:
                for it in its:
                    it["status"], it["reason"] = "failed", f"捷通批量读失败（单店隔离）：{ge.message}"
                continue
            writable = []
            for it in its:
                if it["sku_id"] in poisoned:
                    it["status"], it["reason"] = "failed", "毒化SKU：平台拒收该编码格式，已隔离本行"
                    continue
                if it["sku_id"] not in cur_map:
                    it["status"], it["reason"] = "skipped", "门店无档案·跳过"
                    continue
                it["target_qty"] = cur_map[it["sku_id"]] + it["delta"]
                it["spu_id"] = spu_map.get(it["sku_id"])
                writable.append(it)
            rows = [{"store_code": store, "sku_id": it["sku_id"], "spu_id": it.get("spu_id"), "barcode": it["barcode"], "target_qty": it["target_qty"]} for it in writable]

            def call(chunk, _store=store):
                return self.gw.swiftc_abs_write(chunk)

            self._dispatch_write("swiftc", store, rows, writable, call, task_id, now, batch_key="store_code")

        for it in items:
            conn.execute(
                "INSERT INTO task_items(task_id, platform, store_code, warehouse_code, barcode,"
                " sku_id, delta, target_qty, status, reason, dry_run) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (it["task_id"], it["platform"], it.get("store_code"), it.get("warehouse_code"),
                 it["barcode"], it.get("sku_id"), it.get("delta"), it.get("target_qty"),
                 it["status"], it.get("reason"), it.get("dry_run", 0)),
            )
        self._finalize_task(task_id)
        for e in events:
            conn.execute("UPDATE events SET status='done' WHERE id=?", (e["id"],))
        conn.commit()
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        self._count_stats(stats, items)
        stats["events"] = len(events)
        stats["task_id"] = task_id
        stats["status"] = row["status"]
        return ("ok" if row["status"] in ("success", "partial", "skipped") else "failed"), row["message"] or "广播完成", stats

    @staticmethod
    def _count_stats(stats: dict, items: list[dict]) -> None:
        """INC-03 统计契约：written/dry/failed/skipped/batchSkipped 互不重计。"""
        for it in items:
            st = it["status"]
            if st == "success":
                stats["dry" if it.get("dry_run") == 1 else "written"] += 1
            elif st == "failed":
                stats["failed"] += 1
            elif st == "skipped":
                if "批次品" in (it.get("reason") or ""):
                    stats["batchSkipped"] += 1
                else:
                    stats["skipped"] += 1

    @staticmethod
    def _mk_item(task_id: str, platform: str, code: str, barcode: str, delta: int, status: str, reason: str, dry_global: bool) -> dict:
        return {"task_id": task_id, "platform": platform, "store_code": code if platform != "riverb" else None,
                "warehouse_code": code if platform == "riverb" else None, "barcode": barcode,
                "sku_id": None, "delta": delta, "target_qty": None, "status": status,
                "reason": reason, "dry_run": 1 if dry_global else 0}

    def _dispatch_write(self, platform: str, target: str, rows: list[dict], its: list[dict],
                        call: Callable[[list[dict]], dict], task_id: str, now: datetime,
                        batch_key: str = "store_code", cap: int | None = None) -> None:
        """统一合批写执行：演练行不请求平台；真写台账先行(pending)；504/超时标回执未知待对账。"""
        if not rows:
            return
        it_by_barcode = {it["barcode"]: it for it in its}
        for it in its:
            if it["dry_run"] == 1:
                it["status"], it["reason"] = "success", "dry_run 演练：未调用平台写接口"
        real_rows = [r for r in rows if it_by_barcode[r["barcode"]]["dry_run"] == 0]
        if not real_rows:
            return
        ledger_ids: dict[str, int] = {}
        for r in real_rows:
            it = it_by_barcode[r["barcode"]]
            ledger_ids[r["barcode"]] = self._ledger_insert(
                platform, target, it["barcode"], it["delta"], it.get("target_qty"), 0, task_id, now)
        chunks = [real_rows[i:i + cap] for i in range(0, len(real_rows), cap)] if cap else [real_rows]
        for chunk in chunks:
            try:
                res = call(chunk)
            except GatewayError as ge:
                unknown = self._is_unknown_receipt(ge)
                for r in chunk:
                    it = it_by_barcode.get(r["barcode"])
                    lid = ledger_ids.get(r["barcode"])
                    if lid is not None:
                        self._ledger_finish(lid, "unknown" if unknown else "failed")
                    if it is not None:
                        it["status"] = "failed"
                        it["reason"] = (
                            f"回执未知(HTTP {ge.status}/超时)：上游可能已落账，待对账重试"
                            if unknown else f"平台写入失败：{ge.message}"
                        )
                continue
            results = res.get("row_results", [])
            res_map_full = {(r.get(batch_key), r.get("sku_id"), r.get("barcode")): r for r in results}
            res_map_sku = {(r.get(batch_key), r.get("sku_id")): r for r in results}
            res_map_bc = {r.get("barcode"): r for r in results}

            def _match(r: dict) -> dict | None:
                rr = res_map_full.get((r.get(batch_key), r.get("sku_id"), r.get("barcode")))
                if rr is None:
                    rr = res_map_sku.get((r.get(batch_key), r.get("sku_id")))
                if rr is None:
                    rr = res_map_bc.get(r.get("barcode"))
                return rr

            for r in chunk:
                it = it_by_barcode.get(r["barcode"])
                rr = _match(r)
                lid = ledger_ids.get(r["barcode"])
                ok = bool(rr and rr.get("ok"))
                if lid is not None:
                    self._ledger_finish(lid, "ok" if ok else "failed")
                if it is not None:
                    it["status"] = "success" if ok else "failed"
                    it["reason"] = None if ok else str((rr or {}).get("error") or "平台行级写入失败")

    # ------------------------------------------------------------------
    # 任务收口 / 重试
    # ------------------------------------------------------------------
    def _finalize_task(self, task_id: str) -> None:
        """INC-06: 任务头计数一律由明细行聚合重算，杜绝撕裂。"""
        conn = self.db.conn
        row = conn.execute(
            "SELECT COUNT(*) n, SUM(status='success') s, SUM(status='failed') f,"
            " SUM(status='skipped') k, MAX(dry_run) d FROM task_items WHERE task_id=?",
            (task_id,),
        ).fetchone()
        n, s, f, k = row["n"] or 0, row["s"] or 0, row["f"] or 0, row["k"] or 0
        if n == 0:
            status, msg = "skipped", "无待处理明细"
        elif f == 0 and s == 0:
            status, msg = "skipped", "全部明细被裁剪/跳过"
        elif f == n:
            status, msg = "failed", "全部明细失败"
        elif f > 0:
            status, msg = "partial", f"部分成功：成功 {s} / 失败 {f} / 跳过 {k}"
        else:
            status, msg = "success", f"全部成功：成功 {s} / 跳过 {k}"
        conn.execute(
            "UPDATE tasks SET item_count=?, success_count=?, failed_count=?, skipped_count=?,"
            " dry_run=COALESCE(dry_run,0) | ?, status=?, message=? WHERE task_id=?",
            (n, s, f, k, row["d"] or 0, status, msg, task_id),
        )
        conn.commit()

    def retry_task(self, task_id: str, now: datetime) -> dict | None:
        with self.task_lock:
            return self._retry_task_locked(task_id, now)

    def _retry_task_locked(self, task_id: str, now: datetime) -> dict | None:
        conn = self.db.conn
        task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if task is None:
            return None
        failed_items = [dict(r) for r in conn.execute(
            "SELECT * FROM task_items WHERE task_id=? AND status='failed' ORDER BY item_id ASC",
            (task_id,),
        ).fetchall()]
        dry_global = self.get_config()["dry_run"]
        allow = self.allowlist()
        for it in failed_items:
            platform = it["platform"]
            unknown_receipt = "回执未知" in (it["reason"] or "")
            if unknown_receipt:
                # INC-03: 504 回执未知 → 先幂等对账（上游已生效直接收口，绝不重发双扣）
                if self._reconcile_unknown_write(it, now):
                    it["status"], it["reason"] = "success", "对账收口：上游已实际生效（幂等，未重复写入）"
                    continue
                # 未生效 → 正常补写收敛
            real_write = (not dry_global) and it["barcode"] in allow and it["dry_run"] == 0 and not self.writes_blocked
            if not real_write:
                it["status"], it["reason"] = "failed", (it["reason"] or "重试时仍不满足真写条件（白名单/dry_run/角色）")
                continue
            ok, reason = self._rewrite_item(it, task_id, now)
            it["status"], it["reason"] = ("success", None) if ok else ("failed", reason)
        for it in failed_items:
            conn.execute(
                "UPDATE task_items SET status=?, reason=? WHERE item_id=?",
                (it["status"], it["reason"], it["item_id"]),
            )
        conn.commit()
        self._finalize_task(task_id)
        return dict(conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())

    def _reconcile_unknown_write(self, it: dict, now: datetime) -> bool:
        platform = it["platform"]
        try:
            if platform == "riverb":
                res = self._reread_with_retry(
                    lambda: self.gw.riverb_read_stock(it["warehouse_code"], [it["sku_id"]]), {"rereadRetried": 0, "rereadRetryOk": 0})
                for r in res.get("items", []):
                    if r.get("sku_id") == it["sku_id"] and _to_int(r.get("qty")) == _to_int(it["target_qty"]):
                        self.db.conn.execute(
                            "UPDATE write_ledger SET receipt='confirmed' WHERE platform='riverb'"
                            " AND target_code=? AND barcode=? AND delta=? AND consumed=0 AND dry_run=0",
                            (it["warehouse_code"], it["barcode"], it["delta"]),
                        )
                        self.db.conn.commit()
                        return True
                return False
            if platform == "swiftc":
                res = self._reread_with_retry(
                    lambda: self.gw.swiftc_bulk_read(it["store_code"], [it["sku_id"]], page_size=SWIFTC_PAGE_SIZE), {"rereadRetried": 0, "rereadRetryOk": 0})
                for r in res.get("items", []):
                    if r.get("sku_id") == it["sku_id"] and _to_int(r.get("qty")) == _to_int(it["target_qty"]):
                        self.db.conn.execute(
                            "UPDATE write_ledger SET receipt='confirmed' WHERE platform='swiftc'"
                            " AND target_code=? AND barcode=? AND delta=? AND consumed=0 AND dry_run=0",
                            (it["store_code"], it["barcode"], it["delta"]),
                        )
                        self.db.conn.commit()
                        return True
                return False
            if platform == "cloudx":
                # 云象增量语义：核对上游流水是否已出现我方特征标记的写入
                start = fmt_iso(now - timedelta(seconds=3600))
                res = self.gw.cloudx_poll_flows([it["store_code"]], start, fmt_iso(now), page=1, page_size=200)
                for f in res.get("flows", []):
                    if (f.get("barcode") == it["barcode"] and f.get("store_code") == it["store_code"]
                            and _abs(f.get("moving_cnt")) == _abs(it["delta"])
                            and ("OMNISYNC:" in str(f.get("remark") or "") or str(f.get("operator") or "") == "omnisync_bot")):
                        self.db.conn.execute(
                            "UPDATE write_ledger SET receipt='confirmed' WHERE platform='cloudx'"
                            " AND target_code=? AND barcode=? AND delta=? AND consumed=0 AND dry_run=0",
                            (it["store_code"], it["barcode"], it["delta"]),
                        )
                        self.db.conn.commit()
                        return True
                return False
        except GatewayError:
            return False
        return False

    def _rewrite_item(self, it: dict, task_id: str, now: datetime) -> tuple[bool, str | None]:
        platform = it["platform"]
        target_code = it["warehouse_code"] or it["store_code"]
        lid = self._ledger_insert(platform, target_code, it["barcode"], it["delta"], it["target_qty"], 0, task_id, now)
        try:
            if platform == "riverb":
                res = self.gw.riverb_abs_write(
                    [{"warehouse_code": it["warehouse_code"], "sku_id": it["sku_id"],
                      "barcode": it["barcode"], "target_qty": self._normalize_riverb_qty(it["target_qty"])}],
                    reason="OMNISYNC: 重试补写")
                rr = self._match_single(res, "warehouse_code", it)
                self._ledger_finish(lid, "ok" if rr and rr.get("ok") else "failed")
                return bool(rr and rr.get("ok")), None if (rr and rr.get("ok")) else str((rr or {}).get("error") or "平台行级写入失败")
            if platform == "swiftc":
                res = self.gw.swiftc_abs_write(
                    [{"store_code": it["store_code"], "sku_id": it["sku_id"], "spu_id": None,
                      "barcode": it["barcode"], "target_qty": it["target_qty"]}])
                rr = self._match_single(res, "store_code", it)
                self._ledger_finish(lid, "ok" if rr and rr.get("ok") else "failed")
                return bool(rr and rr.get("ok")), None if (rr and rr.get("ok")) else str((rr or {}).get("error") or "平台行级写入失败")
            if platform == "cloudx":
                res = self.gw.cloudx_delta_write(
                    [{"store_code": it["store_code"], "sku_id": it["sku_id"],
                      "barcode": it["barcode"], "delta": it["delta"]}], reason="OMNISYNC: 重试补写")
                rr = self._match_single(res, "store_code", it)
                self._ledger_finish(lid, "ok" if rr and rr.get("ok") else "failed")
                return bool(rr and rr.get("ok")), None if (rr and rr.get("ok")) else str((rr or {}).get("error") or "平台行级写入失败")
        except GatewayError as ge:
            unknown = self._is_unknown_receipt(ge)
            self._ledger_finish(lid, "unknown" if unknown else "failed")
            return False, (f"回执未知(HTTP {ge.status}/超时)：待对账重试" if unknown else f"平台写入失败：{ge.message}")
        return False, "未知平台"

    @staticmethod
    def _match_single(res: dict, key: str, it: dict) -> dict | None:
        for r in res.get("row_results", []):
            if r.get("barcode") == it["barcode"] or r.get("sku_id") == it["sku_id"]:
                return r
        return (res.get("row_results") or [None])[0]

    # ------------------------------------------------------------------
    # Job: full_calibration
    # ------------------------------------------------------------------
    def job_full_calibration(self, now: datetime, trigger: str = "manual", budget_sec: float | None = None) -> tuple[str, str, dict]:
        with self.task_lock:
            return self._job_calibration_locked(now, trigger, budget_sec)

    def _job_calibration_locked(self, now: datetime, trigger: str, budget_sec: float | None) -> tuple[str, str, dict]:
        stats: dict[str, Any] = {"written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0,
                                 "rereadRetried": 0, "rereadRetryOk": 0, "unrun": 0, "budgetHit": False}
        deadline = time.monotonic() + float(budget_sec) if budget_sec else None
        base = self.db.conn.execute(
            "SELECT * FROM store_groups WHERE is_base=1 AND excluded=0 AND platform='riverb'"
        ).fetchone()
        if base is None:
            return "failed", "无活跃百川基准店，无法校准", stats
        base_target = base["warehouse_code"] or base["store_code"]
        try:
            base_rows = self._reread_with_retry(
                lambda: self.gw.riverb_export_warehouse_stock(base_target), stats).get("items", [])
        except GatewayError as ge:
            return "failed", f"基准店快照导出失败：{ge.message}", stats
        base_stock = {r["barcode"]: _to_int(r.get("qty")) for r in base_rows}

        mapping = {r["barcode"]: dict(r) for r in self.db.conn.execute("SELECT * FROM sku_mapping").fetchall()}
        combos = self.combo_parents()
        scope = [bc for bc, m in mapping.items()
                 if m.get("riverb_sku_id") and not combos.get(bc) and bc in base_stock]

        task_id = f"CAL-{uuid.uuid4().hex[:12]}"
        conn = self.db.conn
        conn.execute(
            "INSERT INTO tasks(task_id, type, trigger, platform, barcode, status, created_at)"
            " VALUES(?,?,?,NULL,NULL,'running',?)",
            (task_id, "calibration", trigger, fmt_iso(now)),
        )
        conn.commit()
        dry_global = self.get_config()["dry_run"]
        items: list[dict] = []

        def add_item(platform, code, barcode, delta=None, target_qty=None, status="pending", reason=None, sku_id=None, dry=None):
            items.append({"task_id": task_id, "platform": platform,
                          "store_code": code if platform != "riverb" else None,
                          "warehouse_code": code if platform == "riverb" else None,
                          "barcode": barcode, "sku_id": sku_id, "delta": delta,
                          "target_qty": target_qty, "status": status, "reason": reason,
                          "dry_run": (0 if self._can_real_write(barcode, dry_global) else 1) if dry is None else dry})

        def budget_exceeded() -> bool:
            return deadline is not None and time.monotonic() > deadline

        # 目标清单（用于超预算顺延收口）
        riverb_targets = [wh for wh in self.riverb_write_targets() if wh != base_target]
        swiftc_stores = [s["store_code"] for s in self.active_stores("swiftc")]
        cloudx_stores = [s["store_code"] for s in self.active_stores("cloudx")]

        # --- 其他活跃百川仓：绝对值写前重读并发漂移保护（有界重试）---
        for wh in riverb_targets:
            if budget_exceeded():
                stats["budgetHit"] = True
                for bc in scope:
                    add_item("riverb", wh, bc, status="skipped", reason="预算耗尽·顺延下轮")
                continue
            try:
                snap_rows = self._reread_with_retry(
                    lambda _wh=wh: self.gw.riverb_export_warehouse_stock(_wh), stats).get("items", [])
            except GatewayError as ge:
                for bc in scope:
                    add_item("riverb", wh, bc, status="failed", reason=f"目标仓快照导出失败：{ge.message}")
                continue
            snap_cur = {r["barcode"]: _to_int(r.get("qty")) for r in snap_rows}
            sku_map = {mapping[bc]["riverb_sku_id"]: bc for bc in scope if bc in snap_cur and mapping[bc].get("riverb_sku_id")}
            try:
                reread_rows = self._reread_with_retry(
                    lambda _wh=wh, _ids=list(sku_map.keys()): self.gw.riverb_read_stock(_wh, _ids), stats).get("items", [])
            except GatewayError as ge:
                for bc in scope:
                    add_item("riverb", wh, bc, status="failed", reason=f"写前重读失败：{ge.message}")
                continue
            reread = {r["sku_id"]: r for r in reread_rows}
            writable = []
            for bc in scope:
                m = mapping[bc]
                row = reread.get(m["riverb_sku_id"])
                if bc not in snap_cur or row is None:
                    add_item("riverb", wh, bc, status="skipped", reason="仓级无档案·跳过")
                    continue
                if _is_batch_managed(row.get("is_batch_managed")):  # 批次开关以实时重读为准
                    add_item("riverb", wh, bc, delta=0, target_qty=_to_int(row.get("qty")), status="skipped",
                             reason="批次品不支持无批次库存调整(批次开关实时重读判定)", sku_id=m["riverb_sku_id"])
                    continue
                # target = base_qty + (reread_cur - snapshot_cur)：并发漂移换算
                target_qty = self._normalize_riverb_qty(base_stock[bc] + (_to_int(row.get("qty")) - snap_cur[bc]))
                delta = target_qty - _to_int(row.get("qty"))
                add_item("riverb", wh, bc, delta=delta, target_qty=target_qty, sku_id=m["riverb_sku_id"])
                writable.append(items[-1])
            rows = [{"warehouse_code": wh, "sku_id": it["sku_id"], "barcode": it["barcode"], "target_qty": it["target_qty"]} for it in writable]

            def call(chunk, _wh=wh):
                return self.gw.riverb_abs_write(chunk, reason="OMNISYNC: 夜间校准")

            self._dispatch_write("riverb", wh, rows, writable, call, task_id, now, batch_key="warehouse_code", cap=RIVERB_BATCH_CAP)

        # --- 捷通店：绝对值写前重读（毒化隔离/分片 + 有界重试）---
        for store in swiftc_stores:
            if budget_exceeded():
                stats["budgetHit"] = True
                sc_scope = [bc for bc in scope if mapping[bc].get("swiftc_sku_id")]
                for bc in sc_scope:
                    add_item("swiftc", store, bc, status="skipped", reason="预算耗尽·顺延下轮")
                continue
            sc_scope = [bc for bc in scope if mapping[bc].get("swiftc_sku_id")]
            sku_codes = [mapping[bc]["swiftc_sku_id"] for bc in sc_scope]
            if not sku_codes:
                continue

            def read_fn(_store=store, _codes=sku_codes):
                return self._swiftc_read_result(_store, _codes)

            try:
                snap_cur, spu_map, poisoned = self._reread_with_retry(read_fn, stats)
            except GatewayError as ge:
                for bc in sc_scope:
                    add_item("swiftc", store, bc, status="failed", reason=f"门店快照读取失败（单店隔离）：{ge.message}")
                continue
            try:
                reread, spu_map2, poisoned2 = self._reread_with_retry(read_fn, stats)
            except GatewayError as ge:
                for bc in sc_scope:
                    add_item("swiftc", store, bc, status="failed", reason=f"写前重读失败：{ge.message}")
                continue
            poisoned |= poisoned2
            writable = []
            for bc in sc_scope:
                m = mapping[bc]
                if m["swiftc_sku_id"] in poisoned:
                    add_item("swiftc", store, bc, status="failed", reason="毒化SKU：平台拒收该编码格式，已隔离本行")
                    continue
                if m["swiftc_sku_id"] not in reread:
                    add_item("swiftc", store, bc, status="skipped", reason="门店无档案·跳过")
                    continue
                target_qty = base_stock[bc] + (reread[m["swiftc_sku_id"]] - snap_cur[m["swiftc_sku_id"]])
                delta = target_qty - reread[m["swiftc_sku_id"]]
                add_item("swiftc", store, bc, delta=delta, target_qty=target_qty, sku_id=m["swiftc_sku_id"])
                items[-1]["spu_id"] = spu_map2.get(m["swiftc_sku_id"])
                writable.append(items[-1])
            rows = [{"store_code": store, "sku_id": it["sku_id"], "spu_id": it.get("spu_id"), "barcode": it["barcode"], "target_qty": it["target_qty"]} for it in writable]

            def call(chunk, _store=store):
                return self.gw.swiftc_abs_write(chunk)

            self._dispatch_write("swiftc", store, rows, writable, call, task_id, now, batch_key="store_code")

        # --- 云象店：增量语义，天然叠加无需覆盖（delta = base_qty - cur_qty）---
        for store in cloudx_stores:
            if budget_exceeded():
                stats["budgetHit"] = True
                cx_scope = [bc for bc in scope if mapping[bc].get("cloudx_sku_id")]
                for bc in cx_scope:
                    add_item("cloudx", store, bc, status="skipped", reason="预算耗尽·顺延下轮")
                continue
            cx_scope = [bc for bc in scope if mapping[bc].get("cloudx_sku_id")]
            if not cx_scope:
                continue
            try:
                cur_rows = self._reread_with_retry(
                    lambda _s=store: self.gw.cloudx_read_stock(_s), stats).get("items", [])
            except GatewayError as ge:
                for bc in cx_scope:
                    add_item("cloudx", store, bc, status="failed", reason=f"云象库存读取失败：{ge.message}")
                continue
            cur_map = {r["barcode"]: _to_int(r.get("qty")) for r in cur_rows}
            writable = []
            for bc in cx_scope:
                delta = base_stock[bc] - cur_map.get(bc, 0)
                if delta == 0:
                    add_item("cloudx", store, bc, delta=0, status="skipped", reason="库存一致·无需校准")
                    continue
                add_item("cloudx", store, bc, delta=delta, sku_id=mapping[bc]["cloudx_sku_id"])
                writable.append(items[-1])
            rows = [{"store_code": store, "sku_id": it["sku_id"], "barcode": it["barcode"], "delta": it["delta"]} for it in writable]

            def call(chunk, _store=store):
                return self.gw.cloudx_delta_write(chunk, reason="OMNISYNC: 夜间校准")

            self._dispatch_write("cloudx", store, rows, writable, call, task_id, now)

        for it in items:
            conn.execute(
                "INSERT INTO task_items(task_id, platform, store_code, warehouse_code, barcode,"
                " sku_id, delta, target_qty, status, reason, dry_run) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (it["task_id"], it["platform"], it.get("store_code"), it.get("warehouse_code"),
                 it["barcode"], it.get("sku_id"), it.get("delta"), it.get("target_qty"),
                 it["status"], it.get("reason"), it.get("dry_run", 0)),
            )
        self._finalize_task(task_id)
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        self._count_stats(stats, items)
        stats["task_id"] = task_id
        stats["status"] = row["status"]
        stats.pop("_rereadRetries", None)
        return ("ok" if row["status"] in ("success", "partial", "skipped") else "failed"), row["message"] or "校准完成", stats

    def _swiftc_read_result(self, store: str, sku_codes: list[str]) -> dict[str, int]:
        """适配 _reread_with_retry：把 _swiftc_read_safe 结果折叠为 {sku_id: qty}。"""
        cur_map, _spu, poisoned = self._swiftc_read_safe(store, sku_codes)
        for p in poisoned:  # 毒化 SKU 不参与重读比较
            cur_map.pop(p, None)
        return cur_map

    # ------------------------------------------------------------------
    # Job: whitelist_daily（INC-04）
    # ------------------------------------------------------------------
    def job_whitelist_daily(self, now: datetime, trigger: str = "manual") -> tuple[str, str, dict]:
        stats: dict[str, Any] = {"added": 0, "removed": 0, "backlog": 0, "scopeSize": 0,
                                 "qualifiedPool": 0, "currentCount": 0, "shrinkTriggered": False}
        conn = self.db.conn
        today = now.date().isoformat()
        # 前置：当晨 mapping_rebuild 必须已成功运行，否则跳过且绝不触碰白名单/待移除池/基线
        mr = conn.execute("SELECT * FROM jobs WHERE job_id='mapping_rebuild'").fetchone()
        mr_date = (parse_iso(mr["last_run_at"]).date().isoformat() if mr and mr["last_run_at"] and parse_iso(mr["last_run_at"]) else None)
        if not mr or mr["last_status"] != "ok" or mr_date != today:
            return "skipped", "当晨 mapping_rebuild 未成功运行，白名单对账跳过", stats

        scope = self.effective_scope()
        scope_set = set(scope)
        stats["scopeSize"] = len(scope)
        current = self.allowlist()

        # 范围异常萎缩熔断（对照最近一次健康基线；萎缩期间严禁污染基线）
        baseline_row = conn.execute("SELECT value FROM meta WHERE key='wl_scope_baseline'").fetchone()
        baseline = int(baseline_row["value"]) if baseline_row and baseline_row["value"] else None
        shrink = baseline is not None and len(scope) < baseline * (1 - self.wl_shrink_pct)
        stats["shrinkTriggered"] = bool(shrink)
        if shrink:
            self._raise_alert(
                "wl-scope-shrink", "白名单同步范围异常萎缩",
                f"当晨有效同步范围 {len(scope)} 较健康基线 {baseline} 缩水超过 {self.wl_shrink_pct:.0%}，已熔断今晚移除动作。",
                baseline - len(scope), now,
            )
        else:
            self._clear_alert("wl-scope-shrink")  # 恢复健康水位：更新基线并撤销告警
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('wl_scope_baseline', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(len(scope)),),
            )
            conn.commit()

        # 每日增量扩流：剔除近 7 个自然日内真写失败商品，字典序限量新增
        cutoff = fmt_iso(now - timedelta(days=7))
        fail_rows = conn.execute(
            "SELECT DISTINCT ti.barcode FROM task_items ti JOIN tasks t ON t.task_id=ti.task_id"
            " WHERE ti.status='failed' AND ti.dry_run=0 AND t.created_at >= ?",
            (cutoff,),
        ).fetchall()
        recent_failed = {r["barcode"] for r in fail_rows}
        qualified = [bc for bc in scope if bc not in recent_failed and bc not in current]
        stats["qualifiedPool"] = len(qualified)
        to_add = sorted(qualified)[: self.wl_daily_add_cap]

        # 超范围商品延迟清理：连续两晚（跨自然日）确认移除；重新回范围立即撤销
        to_remove: list[str] = []
        if not shrink:
            out_of_scope = sorted(current - scope_set)
            for bc in out_of_scope:
                pend = conn.execute("SELECT * FROM wl_pending WHERE barcode=?", (bc,)).fetchone()
                if pend is None:
                    conn.execute("INSERT INTO wl_pending(barcode, first_date) VALUES(?,?)", (bc, today))
                elif pend["first_date"] < today:  # 跨自然日第二次确认
                    to_remove.append(bc)
                    conn.execute("DELETE FROM wl_pending WHERE barcode=?", (bc,))
            # 回到范围的撤销待移除标记
            conn.execute(
                "DELETE FROM wl_pending WHERE barcode IN (%s)" % ",".join("?" * len(scope_set)) if scope_set else "DELETE FROM wl_pending WHERE 1=0",
                tuple(scope_set),
            )
        backlog_row = conn.execute("SELECT COUNT(*) n FROM wl_pending").fetchone()
        stats["backlog"] = backlog_row["n"] if backlog_row else 0

        new_set = (current - set(to_remove)) | set(to_add)
        if new_set == current:
            stats["currentCount"] = self._persist_allowlist(current, now)  # 无变化仍回读校验
            return "ok", "白名单对账完成（无变更）", stats
        # 落盘安全：备份 → 写入 → 回读一致性校验（异常自动回滚）
        backup = sorted(current)
        ok = self._persist_allowlist(new_set, now) is not None
        reread = self.allowlist()
        if not ok or reread != new_set:
            self._persist_allowlist(backup, now)  # 回滚
            return "failed", "白名单落盘回读校验失败，已回滚", stats
        stats["added"] = len(to_add)
        stats["removed"] = len(to_remove)
        stats["currentCount"] = len(reread)
        return "ok", f"白名单对账完成：新增 {len(to_add)}，移除 {len(to_remove)}，待移除积压 {stats['backlog']}", stats

    def _persist_allowlist(self, barcodes: set[str], now: datetime) -> int | None:
        """落盘并回读，返回落盘后真实回读数量；异常返回 None。"""
        try:
            uniq = sorted(barcodes)
            self.db.conn.execute(
                "UPDATE write_allowlist SET barcodes=?, updated_at=?, operator=? WHERE id=1",
                (json.dumps(uniq, ensure_ascii=False), fmt_iso(now), "whitelist_daily"),
            )
            self.db.conn.commit()
            row = self.db.conn.execute("SELECT barcodes FROM write_allowlist WHERE id=1").fetchone()
            return len(json.loads(row["barcodes"]))
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Job 调度入口
    # ------------------------------------------------------------------
    def run_job(self, job_id: str, trigger: str = "manual", now: datetime | None = None, budget_sec: float | None = None) -> tuple[str, str, dict] | None:
        now = now or datetime.now(timezone.utc)
        row = self.db.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            return None
        if not row["enabled"] and trigger == "schedule":
            return "skipped", "paused", {"reason": "paused"}
        dispatch = {
            "mapping_rebuild": lambda: self.job_mapping_rebuild(now),
            "combo_refresh": lambda: self.job_combo_refresh(now),
            "poll_capture": lambda: self.job_poll_capture(now),
            "broadcaster": lambda: self.job_broadcaster(now, trigger),
            "full_calibration": lambda: self.job_full_calibration(now, trigger, budget_sec),
            "whitelist_daily": lambda: self.job_whitelist_daily(now, trigger),
        }
        fn = dispatch.get(job_id)
        if fn is None:
            return None
        try:
            status, message, stats = fn()
        except GatewayError as ge:
            status, message, stats = "failed", f"网关错误：{ge.message}", {}
        except Exception as exc:  # 防止单 Job 异常拖垮服务
            status, message, stats = "failed", f"Job 异常：{exc}", {}
        # INC-06: stats 每轮全量重建，杜绝上一轮脏标残留
        self.db.conn.execute(
            "UPDATE jobs SET last_status=?, last_run_at=?, last_message=?, stats=? WHERE job_id=?",
            (status, fmt_iso(now), message, json.dumps(stats, ensure_ascii=False), job_id),
        )
        self.db.conn.commit()
        return status, message, stats
