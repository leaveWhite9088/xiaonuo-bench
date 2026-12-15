# -*- coding: utf-8 -*-
"""仓储层：连接池、写串行锁、读缓存与全部 SQL 访问。

设计取舍：
  * **写串行锁**：所有写事务在同一把可重入锁内串行执行，配合 ``BEGIN IMMEDIATE``，
    既保证「读-改-写」（阶梯累计额、预算池、余额）不会丢失更新，也避免 SQLite
    busy handler 的指数退避拖垮压测吞吐；
  * **连接池**：模板 ``db.connect()`` 每次要跑 4 条 PRAGMA，HTTP 线程又是每请求新建，
    因此这里复用连接，把每请求固定开销压到最低；
  * **读缓存**：组织树 / 骑手 / 门店状态 / 国家规则都是「读多写少 + 只追加」的数据，
    整表载入内存后按双时间线解析；写入提交后才失效缓存，事务回滚不会污染缓存。
"""
from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
import json
import sqlite3
import threading

from db import DatabaseManager, FaultInjectedError, check_stage_fault, get_fault_stage
from money import ZERO, from_micro, to_micro

PLATFORM_ENTITY = "PLATFORM"
TAX_ENTITY = "TAX_AUTHORITY"

_MISSING = object()


def entry_id_of(entry_pk: int) -> str:
    """总账分录号：由自增主键派生，保持 ``LE_0001`` 形态。"""
    return f"LE_{int(entry_pk):04d}"


class _RequestState(threading.local):
    def __init__(self) -> None:
        super().__init__()
        self.memo: dict = {}
        self.dirty: set = set()


def _pick_version(versions, at_ts: int, sys_ts: int):
    """双时间线取版本：业务时间生效且系统已知，取 (生效时间, 记录时间, id) 最大者。"""
    best = None
    best_key = None
    for row in versions:
        if row["effective_from_ts"] > at_ts:
            continue
        if row["recorded_at_ts"] > sys_ts:
            continue
        effective_to = row.get("effective_to_ts")
        if effective_to is not None and effective_to <= at_ts:
            continue
        key = (row["effective_from_ts"], row["recorded_at_ts"], row["id"])
        if best_key is None or key > best_key:
            best_key = key
            best = row
    return best


class Store:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self._write_lock = threading.RLock()
        self._pool: list = []
        self._pool_lock = threading.Lock()
        self._cache: dict = {}
        self._cache_lock = threading.RLock()
        self._state = _RequestState()

    # ------------------------------------------------------------------ 连接
    def _acquire(self):
        with self._pool_lock:
            if self._pool:
                return self._pool.pop()
        return self.db.connect()

    def _release(self, conn) -> None:
        with self._pool_lock:
            if len(self._pool) < 24:
                self._pool.append(conn)
                return
        try:
            conn.close()
        except Exception:
            pass

    def close_all(self) -> None:
        with self._pool_lock:
            conns, self._pool = self._pool, []
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        with self._cache_lock:
            self._cache.clear()

    @contextmanager
    def read(self):
        conn = self._acquire()
        try:
            yield conn
        finally:
            self._release(conn)

    @contextmanager
    def transaction(self):
        """原子写事务：正常提交并刷新缓存；任何异常（含故障注入）整体回滚。"""
        with self._write_lock:
            conn = self._acquire()
            try:
                sqlite3.Connection.execute(conn, "BEGIN IMMEDIATE")
                try:
                    yield conn
                    self._precommit_fault_check()
                    conn.commit()
                except BaseException:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
                self._flush()
            finally:
                self._release(conn)

    @staticmethod
    def _precommit_fault_check() -> None:
        """提交前统一故障检查点：只要请求带了 ``X-Fault-Inject``，就必然在写事务
        中途（提交之前）抛错并整体回滚，无论注入的阶段名是否命中具名检查点。"""
        stage = get_fault_stage()
        if stage:
            raise FaultInjectedError(f"触发中途故障注入（提交前统一检查点）: {stage}")

    # ------------------------------------------------------------------ 请求级上下文
    def begin_request(self) -> dict:
        self._state.memo = {}
        self._state.dirty = set()
        return self._state.memo

    def _memo(self) -> dict:
        return getattr(self._state, "memo", None) or {}

    def invalidate(self, *names: str) -> None:
        memo = self._memo()
        for name in names:
            self._state.dirty.add(name)
            for key in [k for k in memo if isinstance(k, tuple) and k and k[0] == name]:
                memo.pop(key, None)
            memo.pop(name, None)

    def _flush(self) -> None:
        dirty = getattr(self._state, "dirty", None) or set()
        if dirty:
            with self._cache_lock:
                for name in dirty:
                    self._cache.pop(name, None)
            dirty.clear()

    def cached(self, name: str, loader):
        memo = self._memo()
        if name in memo:
            return memo[name]
        with self._cache_lock:
            value = self._cache.get(name, _MISSING)
        if value is _MISSING:
            with self.read() as conn:
                value = loader(conn)
            with self._cache_lock:
                self._cache[name] = value
        memo[name] = value
        return value

    # ------------------------------------------------------------------ 载入器
    @staticmethod
    def _load_orgs(conn):
        rows = conn.execute(
            "SELECT id, change_id, node_id, node_type, parent_id, country, effective_from,"
            " effective_from_ts, effective_to, effective_to_ts, recorded_at, recorded_at_ts, metadata"
            " FROM org_nodes ORDER BY id"
        ).fetchall()
        index: dict[str, list[dict]] = {}
        for row in rows:
            index.setdefault(row["node_id"], []).append(dict(row))
        return index

    @staticmethod
    def _load_riders(conn):
        rows = conn.execute(
            "SELECT id, rider_id, agent_id, country, tier, effective_from, effective_from_ts,"
            " recorded_at, recorded_at_ts FROM riders ORDER BY id"
        ).fetchall()
        index: dict[str, list[dict]] = {}
        for row in rows:
            index.setdefault(row["rider_id"], []).append(dict(row))
        return index

    @staticmethod
    def _load_status(conn):
        rows = conn.execute(
            "SELECT id, event_id, store_id, status, reason, effective_from, effective_from_ts,"
            " recorded_at, recorded_at_ts FROM store_status_events ORDER BY id"
        ).fetchall()
        index: dict[str, list[dict]] = {}
        for row in rows:
            index.setdefault(row["store_id"], []).append(dict(row))
        return index

    @staticmethod
    def _load_rules(conn):
        rows = conn.execute(
            "SELECT id, rule_id, country, settlement_currency, currency_decimals, effective_from,"
            " effective_from_ts, effective_to, effective_to_ts, published_at, published_at_ts,"
            " tax_mode, default_tax_rate, category_tax_rates, settlement_delay_days,"
            " commission_tiers, annual_rebate_tiers, ext_config, raw FROM country_rules ORDER BY id"
        ).fetchall()
        rules = []
        for row in rows:
            item = dict(row)
            item["category_tax_rates"] = json.loads(item["category_tax_rates"] or "{}")
            item["commission_tiers"] = json.loads(item["commission_tiers"] or "[]")
            item["annual_rebate_tiers"] = json.loads(item["annual_rebate_tiers"] or "[]")
            item["ext_config"] = json.loads(item["ext_config"] or "{}")
            rules.append(item)
        return rules

    # ------------------------------------------------------------------ 双时间线解析
    def orgs_resolved(self, at_ts: int, sys_ts: int) -> dict[str, dict]:
        key = ("orgs", at_ts, sys_ts)
        memo = self._memo()
        if key in memo:
            return memo[key]
        index = self.cached("orgs", self._load_orgs)
        resolved = {}
        for node_id, versions in index.items():
            row = _pick_version(versions, at_ts, sys_ts)
            if row is not None:
                resolved[node_id] = row
        memo[key] = resolved
        return resolved

    def rider_at(self, rider_id: str, at_ts: int, sys_ts: int):
        key = ("riders", rider_id, at_ts, sys_ts)
        memo = self._memo()
        if key in memo:
            return memo[key]
        index = self.cached("riders", self._load_riders)
        row = _pick_version(index.get(rider_id, ()), at_ts, sys_ts)
        memo[key] = row
        return row

    def store_status_at(self, store_id: str, at_ts: int, sys_ts: int) -> str:
        key = ("status", store_id, at_ts, sys_ts)
        memo = self._memo()
        if key in memo:
            return memo[key]
        index = self.cached("status", self._load_status)
        row = _pick_version(index.get(store_id, ()), at_ts, sys_ts)
        status = row["status"] if row is not None else "ACTIVE"
        memo[key] = status
        return status

    def rules(self) -> list[dict]:
        return self.cached("rules", self._load_rules)

    def active_rule(self, country: str, at_ts: int, sys_ts: int):
        key = ("rules", country, at_ts, sys_ts)
        memo = self._memo()
        if key in memo:
            return memo[key]
        best = None
        best_key = None
        for rule in self.rules():
            if rule["country"] != country:
                continue
            if rule["effective_from_ts"] > at_ts:
                continue
            effective_to = rule["effective_to_ts"]
            if effective_to is not None and effective_to <= at_ts:
                continue
            if rule["published_at_ts"] > sys_ts:
                continue
            key2 = (rule["effective_from_ts"], rule["published_at_ts"], rule["id"])
            if best_key is None or key2 > best_key:
                best_key = key2
                best = rule
        memo[key] = best
        return best

    def rule_by_id(self, rule_id: str):
        for rule in self.rules():
            if rule["rule_id"] == rule_id:
                return rule
        return None

    # ------------------------------------------------------------------ 订单与事件
    @staticmethod
    def get_order(conn, order_id: str):
        return conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()

    @staticmethod
    def insert_event(conn, event_id, order_id: str, event_type: str, payload_json: str, recorded_at, recorded_at_ts: int) -> bool:
        cur = conn.execute(
            "INSERT OR IGNORE INTO order_events(event_id, order_id, event_type, payload, recorded_at, recorded_at_ts)"
            " VALUES (?,?,?,?,?,?)",
            (event_id, order_id, event_type, payload_json, recorded_at, recorded_at_ts),
        )
        return cur.rowcount == 1

    @staticmethod
    def pending_events(conn, order_id: str):
        return conn.execute(
            "SELECT id, event_id, order_id, event_type, payload, recorded_at, recorded_at_ts"
            " FROM order_events WHERE order_id = ? AND applied_at_ts IS NULL"
            " ORDER BY recorded_at_ts, id",
            (order_id,),
        ).fetchall()

    @staticmethod
    def mark_events_applied(conn, event_row_ids, ts: int) -> None:
        if not event_row_ids:
            return
        conn.executemany(
            "UPDATE order_events SET applied_at_ts = ? WHERE id = ?",
            [(ts, row_id) for row_id in event_row_ids],
        )

    # ------------------------------------------------------------------ 总账与资金池
    @staticmethod
    def insert_ledger(conn, *, order_id, entry_type, period, currency, country, merchant_id, agent_id,
                      rider_id, store_id, amounts: dict, occurred_at, occurred_at_ts, recorded_at,
                      recorded_at_ts, release_due_at_ts, needs_release, rule_id, explanation,
                      source_kind=None, source_id=None, released_at_ts=None):
        """写入一条五方分录，并同步生成资金池过账明细（零金额不落过账行）。

        分录号 ``LE_0001`` 由自增主键派生（见 ``entry_id_of``），避免为取号额外多一次查询。
        ``released_at_ts`` 非空表示该分录立即计入已入账池（争议罚没 / 增值扣费 / 阶梯回补，
        或对已释放订单的售后退款）。
        """
        cur = conn.execute(
            "INSERT INTO ledger_entries(order_id, entry_type, period, currency, country,"
            " merchant_id, agent_id, rider_id, store_id, merchant_delta, platform_delta, agent_delta,"
            " rider_delta, tax_delta, customer_cash_delta, occurred_at, occurred_at_ts, recorded_at,"
            " recorded_at_ts, release_due_at_ts, released_at_ts, needs_release, rule_id, explanation,"
            " source_kind, source_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                order_id, entry_type, period, currency, country,
                merchant_id, agent_id, rider_id, store_id,
                int(amounts.get("merchant", 0)), int(amounts.get("platform", 0)), int(amounts.get("agent", 0)),
                int(amounts.get("rider", 0)), int(amounts.get("tax", 0)), int(amounts.get("customer", 0)),
                occurred_at, occurred_at_ts, recorded_at, recorded_at_ts,
                release_due_at_ts, released_at_ts, 1 if needs_release else 0, rule_id, explanation,
                source_kind, source_id,
            ),
        )
        entry_pk = int(cur.lastrowid)
        entry_id = entry_id_of(entry_pk)

        postings = []
        for entity_id, key in (
            (merchant_id, "merchant"),
            (agent_id, "agent"),
            (rider_id, "rider"),
            (PLATFORM_ENTITY, "platform"),
            (TAX_ENTITY, "tax"),
        ):
            amount = int(amounts.get(key, 0))
            if entity_id and amount:
                postings.append(
                    (entry_pk, order_id, entity_id, currency, amount, entry_type, country,
                     occurred_at_ts, recorded_at_ts, release_due_at_ts, released_at_ts)
                )
        if postings:
            conn.executemany(
                "INSERT INTO postings(entry_ref, order_id, entity_id, currency, amount, entry_type,"
                " country, occurred_at_ts, recorded_at_ts, release_due_at_ts, released_at_ts)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                postings,
            )
        return entry_pk, entry_id

    @staticmethod
    def order_entries(conn, order_id: str, as_of_ts: int):
        return conn.execute(
            "SELECT * FROM ledger_entries WHERE order_id = ? AND recorded_at_ts <= ? ORDER BY id",
            (order_id, as_of_ts),
        ).fetchall()

    @staticmethod
    def balance(conn, entity_id: str, currency: str, as_of_ts: int):
        """单条 SQL 同时聚合担保池与已入账池（as_of 语义：仅统计系统当时已知的过账）。"""
        return conn.execute(
            "SELECT"
            " COALESCE(SUM(CASE WHEN released_at_ts IS NOT NULL AND released_at_ts <= ? THEN amount END), 0) AS settled,"
            " COALESCE(SUM(CASE WHEN released_at_ts IS NULL OR released_at_ts > ? THEN amount END), 0) AS pending"
            " FROM postings WHERE entity_id = ? AND currency = ? AND recorded_at_ts <= ?",
            (as_of_ts, as_of_ts, entity_id, currency, as_of_ts),
        ).fetchone()

    @staticmethod
    def release_due(conn, country, until_ts: int, released_ts: int, release_id: str) -> int:
        """把「业务完成时间 + 担保天数 <= release_until」的在途分录结转至已入账池。"""
        where = (
            "released_at_ts IS NULL AND needs_release = 1"
            " AND release_due_at_ts IS NOT NULL AND release_due_at_ts <= ?"
        )
        params: list = [until_ts]
        if country:
            where += " AND country = ?"
            params.append(country)

        rows = conn.execute(f"SELECT DISTINCT order_id FROM ledger_entries WHERE {where}", params).fetchall()
        count = len(rows)
        if count:
            conn.execute(
                f"UPDATE ledger_entries SET released_at_ts = ?, release_id = ? WHERE {where}",
                [released_ts, release_id, *params],
            )
            check_stage_fault("FAIL_MID_RELEASE")
            posting_where = (
                "released_at_ts IS NULL AND release_due_at_ts IS NOT NULL AND release_due_at_ts <= ?"
            )
            posting_params: list = [until_ts]
            if country:
                posting_where += " AND country = ?"
                posting_params.append(country)
            conn.execute(
                f"UPDATE postings SET released_at_ts = ? WHERE {posting_where}",
                [released_ts, *posting_params],
            )
        return count

    # ------------------------------------------------------------------ 阶梯累计额
    @staticmethod
    def get_gmv(conn, merchant_id, period: str, currency: str) -> Decimal:
        if not merchant_id:
            return ZERO
        row = conn.execute(
            "SELECT gmv_micro FROM merchant_gmv WHERE merchant_id = ? AND period = ? AND currency = ?",
            (merchant_id, period, currency),
        ).fetchone()
        return from_micro(row["gmv_micro"]) if row else ZERO

    @staticmethod
    def add_gmv(conn, merchant_id, period: str, currency: str, delta: Decimal) -> None:
        if not merchant_id or delta == ZERO:
            return
        conn.execute(
            "INSERT INTO merchant_gmv(merchant_id, period, currency, gmv_micro) VALUES (?,?,?,?)"
            " ON CONFLICT(merchant_id, period, currency) DO UPDATE SET gmv_micro = gmv_micro + excluded.gmv_micro",
            (merchant_id, period, currency, to_micro(delta)),
        )

    # ------------------------------------------------------------------ 营销活动池
    @staticmethod
    def _load_campaigns(conn):
        rows = conn.execute(
            "SELECT id, campaign_id, country, currency, budget_cap, budget_cap_micro, platform_ratio,"
            " agent_ratio, merchant_ratio, min_order_amount, allowed_categories, effective_from,"
            " effective_from_ts, effective_to, effective_to_ts, recorded_at, recorded_at_ts"
            " FROM campaigns ORDER BY id"
        ).fetchall()
        index: dict[str, list[dict]] = {}
        for row in rows:
            item = dict(row)
            item["allowed_categories"] = json.loads(item["allowed_categories"] or "null")
            index.setdefault(item["campaign_id"], []).append(item)
        return index

    def campaign_at(self, campaign_id: str, at_ts: int, sys_ts: int):
        key = ("campaigns", campaign_id, at_ts, sys_ts)
        memo = self._memo()
        if key in memo:
            return memo[key]
        index = self.cached("campaigns", self._load_campaigns)
        row = _pick_version(index.get(campaign_id, ()), at_ts, sys_ts)
        memo[key] = row
        return row

    @staticmethod
    def campaign_used(conn, campaign_id: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(SUM(amount_micro), 0) AS used FROM campaign_ledger WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchone()
        return int(row["used"])

    @staticmethod
    def campaign_usage(conn, campaign_id: str, as_of_ts: int):
        used = conn.execute(
            "SELECT COALESCE(SUM(amount_micro), 0) AS used FROM campaign_ledger"
            " WHERE campaign_id = ? AND recorded_at_ts <= ?",
            (campaign_id, as_of_ts),
        ).fetchone()
        orders = conn.execute(
            "SELECT COUNT(*) AS n FROM (SELECT order_id FROM campaign_ledger"
            " WHERE campaign_id = ? AND recorded_at_ts <= ? AND order_id IS NOT NULL"
            " GROUP BY order_id HAVING SUM(amount_micro) > 0)",
            (campaign_id, as_of_ts),
        ).fetchone()
        return int(used["used"]), int(orders["n"])

    @staticmethod
    def insert_campaign_ledger(conn, campaign_id, order_id, coupon_id, amount_micro: int, kind: str,
                               occurred_at_ts: int, recorded_at_ts: int) -> None:
        if not campaign_id or not amount_micro:
            return
        conn.execute(
            "INSERT INTO campaign_ledger(campaign_id, order_id, coupon_id, amount_micro, kind,"
            " occurred_at_ts, recorded_at_ts) VALUES (?,?,?,?,?,?,?)",
            (campaign_id, order_id, coupon_id, amount_micro, kind, occurred_at_ts, recorded_at_ts),
        )

    # ------------------------------------------------------------------ 优惠券
    @staticmethod
    def get_coupon(conn, coupon_id: str):
        if not coupon_id:
            return None
        return conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()

    @staticmethod
    def mark_coupon_used(conn, coupon_id: str, order_id: str, used_at_ts: int) -> None:
        conn.execute(
            "UPDATE coupons SET status = 'USED', used_order_id = ?, used_at_ts = ? WHERE coupon_id = ?",
            (order_id, used_at_ts, coupon_id),
        )

    @staticmethod
    def release_coupon(conn, coupon_id: str) -> None:
        conn.execute(
            "UPDATE coupons SET status = 'ISSUED', used_order_id = NULL, used_at_ts = NULL WHERE coupon_id = ?",
            (coupon_id,),
        )

    # ------------------------------------------------------------------ 专属协议
    @staticmethod
    def _load_contracts(conn):
        rows = conn.execute(
            "SELECT id, contract_id, target_id, target_type, commission_tiers, settlement_delay_days,"
            " effective_from, effective_from_ts, effective_to, effective_to_ts, recorded_at, recorded_at_ts"
            " FROM contracts ORDER BY id"
        ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["commission_tiers"] = json.loads(item["commission_tiers"] or "null")
            items.append(item)
        return items

    def contract_for(self, store_id, merchant_id, at_ts: int, sys_ts: int):
        """协议优先级：门店协议 > 商家协议。"""
        key = ("contracts", store_id, merchant_id, at_ts, sys_ts)
        memo = self._memo()
        if key in memo:
            return memo[key]
        contracts = self.cached("contracts", self._load_contracts)
        chosen = None
        for target in (store_id, merchant_id):
            if not target:
                continue
            best = None
            best_key = None
            for item in contracts:
                if item["target_id"] != target:
                    continue
                if item["effective_from_ts"] > at_ts or item["recorded_at_ts"] > sys_ts:
                    continue
                effective_to = item["effective_to_ts"]
                if effective_to is not None and effective_to <= at_ts:
                    continue
                candidate_key = (item["effective_from_ts"], item["recorded_at_ts"], item["id"])
                if best_key is None or candidate_key > best_key:
                    best_key = candidate_key
                    best = item
            if best is not None:
                chosen = best
                break
        memo[key] = chosen
        return chosen

    # ------------------------------------------------------------------ 售后退款
    @staticmethod
    def insert_refund(conn, *, refund_id, event_id, order_id, reason, status, total_micro, goods_micro,
                      delivery_micro, tax_micro, payload, refunded_at, refunded_at_ts, recorded_at,
                      recorded_at_ts) -> bool:
        cur = conn.execute(
            "INSERT OR IGNORE INTO refunds(refund_id, event_id, order_id, reason, status, total_micro,"
            " goods_micro, delivery_micro, tax_micro, payload, refunded_at, refunded_at_ts, recorded_at,"
            " recorded_at_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (refund_id, event_id, order_id, reason, status, total_micro, goods_micro, delivery_micro,
             tax_micro, payload, refunded_at, refunded_at_ts, recorded_at, recorded_at_ts),
        )
        return cur.rowcount == 1

    @staticmethod
    def pending_refunds(conn, order_id: str):
        return conn.execute(
            "SELECT * FROM refunds WHERE order_id = ? AND applied_at_ts IS NULL"
            " ORDER BY refunded_at_ts, recorded_at_ts, id",
            (order_id,),
        ).fetchall()

    @staticmethod
    def refunds_for_order(conn, order_id: str, as_of_ts: int):
        return conn.execute(
            "SELECT * FROM refunds WHERE order_id = ? AND recorded_at_ts <= ? ORDER BY id",
            (order_id, as_of_ts),
        ).fetchall()

    @staticmethod
    def mark_refund_applied(conn, refund_pk: int, applied_ts: int, entry_ref: int) -> None:
        conn.execute(
            "UPDATE refunds SET status = 'APPLIED', applied_at_ts = ?, entry_ref = ? WHERE id = ?",
            (applied_ts, entry_ref, refund_pk),
        )

    # ------------------------------------------------------------------ 佣金计提与阶梯清算
    @staticmethod
    def insert_accrual(conn, *, order_id, merchant_id, country, period, currency, kind,
                       platform_micro: int, agent_micro: int, occurred_at_ts: int, recorded_at_ts: int,
                       gmv_micro: int = 0, recalc_year=None) -> None:
        if not merchant_id or (not platform_micro and not agent_micro and not gmv_micro):
            return
        conn.execute(
            "INSERT INTO commission_accruals(order_id, merchant_id, country, period, currency, kind,"
            " platform_micro, agent_micro, gmv_micro, recalc_year, occurred_at_ts, recorded_at_ts)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (order_id, merchant_id, country, period, currency, kind, platform_micro, agent_micro,
             gmv_micro, recalc_year, occurred_at_ts, recorded_at_ts),
        )

    @staticmethod
    def accrual_merchants(conn, country, period: str, currency: str):
        """按国家筛出本期有计提的商家（口径仍为商家级，与实时结算的累计额一致）。"""
        sql = "SELECT DISTINCT merchant_id FROM commission_accruals WHERE period = ? AND currency = ?"
        params: list = [period, currency]
        if country:
            sql += " AND country = ?"
            params.append(country)
        sql += " ORDER BY merchant_id"
        return [row["merchant_id"] for row in conn.execute(sql, params).fetchall()]

    @staticmethod
    def accrual_sums(conn, merchant_id: str, period: str, currency: str):
        """该商家本期已收/已退佣金与已回补金额（跨国家，与累计成交额同口径）。"""
        return conn.execute(
            "SELECT"
            " COALESCE(SUM(CASE WHEN kind IN ('ACCRUAL','REVERSAL') THEN platform_micro END), 0) AS booked_platform,"
            " COALESCE(SUM(CASE WHEN kind IN ('ACCRUAL','REVERSAL') THEN agent_micro END), 0) AS booked_agent,"
            " COALESCE(SUM(CASE WHEN kind = 'ADJUSTMENT' THEN platform_micro END), 0) AS adjusted_platform,"
            " COALESCE(SUM(CASE WHEN kind = 'ADJUSTMENT' THEN agent_micro END), 0) AS adjusted_agent"
            " FROM commission_accruals WHERE merchant_id = ? AND period = ? AND currency = ?",
            (merchant_id, period, currency),
        ).fetchone()

    # ------------------------------------------------------------------ 争议冻结
    @staticmethod
    def frozen_amount(conn, entity_id: str, currency: str, as_of_ts: int) -> int:
        row = conn.execute(
            "SELECT COALESCE(SUM(freeze_micro), 0) AS frozen FROM disputes"
            " WHERE merchant_id = ? AND currency = ? AND recorded_at_ts <= ?"
            " AND (resolved_recorded_at_ts IS NULL OR resolved_recorded_at_ts > ?)",
            (entity_id, currency, as_of_ts, as_of_ts),
        ).fetchone()
        return int(row["frozen"])

    @staticmethod
    def get_dispute(conn, dispute_id: str):
        return conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()

    # ------------------------------------------------------------------ 增值服务费
    @staticmethod
    def vas_totals(conn, merchant_id: str, currency: str, period: str | None, as_of_ts: int):
        sql = (
            "SELECT COALESCE(SUM(amount_ex_tax_micro), 0) AS ex_tax, COALESCE(SUM(tax_micro), 0) AS tax"
            " FROM value_added_charges WHERE merchant_id = ? AND currency = ? AND recorded_at_ts <= ?"
        )
        params: list = [merchant_id, currency, as_of_ts]
        if period:
            sql += " AND substr(occurred_at, 1, 7) = ?"
            params.append(period)
        return conn.execute(sql, params).fetchone()

    # ------------------------------------------------------------------ 欠款追偿
    @staticmethod
    def release_entity_due(conn, merchant_id: str, currency: str, until_ts: int, released_ts: int) -> int:
        """把该商家名下已满担保期的在途分录提前结转（含同分录其他方，保持账实一致）。"""
        rows = conn.execute(
            "SELECT DISTINCT entry_ref FROM postings WHERE entity_id = ? AND currency = ?"
            " AND released_at_ts IS NULL AND release_due_at_ts IS NOT NULL AND release_due_at_ts <= ?",
            (merchant_id, currency, until_ts),
        ).fetchall()
        if not rows:
            return 0
        refs = [int(row["entry_ref"]) for row in rows]
        placeholders = ",".join("?" for _ in refs)
        conn.execute(
            f"UPDATE ledger_entries SET released_at_ts = ? WHERE id IN ({placeholders}) AND released_at_ts IS NULL",
            [released_ts, *refs],
        )
        conn.execute(
            f"UPDATE postings SET released_at_ts = ? WHERE entry_ref IN ({placeholders}) AND released_at_ts IS NULL",
            [released_ts, *refs],
        )
        return len(refs)

    # ------------------------------------------------------------------ 审计报表
    @staticmethod
    def entries_for_nodes(conn, node_ids, as_of_ts: int, period: str | None = None):
        if not node_ids:
            return []
        placeholders = ",".join("?" for _ in node_ids)
        sql = (
            "SELECT * FROM ledger_entries WHERE recorded_at_ts <= ?"
            f" AND (store_id IN ({placeholders}) OR merchant_id IN ({placeholders})"
            f" OR agent_id IN ({placeholders}))"
        )
        params: list = [as_of_ts, *node_ids, *node_ids, *node_ids]
        if period:
            sql += " AND period = ?"
            params.append(period)
        sql += " ORDER BY id"
        return conn.execute(sql, params).fetchall()

    @staticmethod
    def rider_entries(conn, rider_id: str, currency: str, as_of_ts: int, period: str | None = None):
        sql = "SELECT * FROM ledger_entries WHERE rider_id = ? AND currency = ? AND recorded_at_ts <= ?"
        params: list = [rider_id, currency, as_of_ts]
        if period:
            sql += " AND period = ?"
            params.append(period)
        sql += " ORDER BY id"
        return conn.execute(sql, params).fetchall()

    @staticmethod
    def merchant_entries(conn, merchant_id: str, currency: str, as_of_ts: int, period: str | None = None):
        sql = "SELECT * FROM ledger_entries WHERE merchant_id = ? AND currency = ? AND recorded_at_ts <= ?"
        params: list = [merchant_id, currency, as_of_ts]
        if period:
            sql += " AND period = ?"
            params.append(period)
        sql += " ORDER BY id"
        return conn.execute(sql, params).fetchall()

    @staticmethod
    def merchant_orders(conn, merchant_id: str, currency: str, as_of_ts: int, period: str | None = None):
        sql = (
            "SELECT order_id, tax_breakdown, settled_at_ts FROM orders"
            " WHERE merchant_id = ? AND settlement_currency = ? AND recorded_at_ts <= ?"
        )
        params: list = [merchant_id, currency, as_of_ts]
        if period:
            sql += " AND substr(settled_at, 1, 7) = ?"
            params.append(period)
        return conn.execute(sql, params).fetchall()

    # ------------------------------------------------------------------ 汇率牌价
    @staticmethod
    def _load_fx_rates(conn):
        rows = conn.execute(
            "SELECT id, base_currency, quote_currency, rate, spread_bps, effective_date,"
            " effective_date_ts, recorded_at, recorded_at_ts FROM fx_rates ORDER BY id"
        ).fetchall()
        index: dict[tuple[str, str], list[dict]] = {}
        for row in rows:
            index.setdefault((row["base_currency"], row["quote_currency"]), []).append(dict(row))
        return index

    def fx_rate_at(self, base: str, quote: str, date_ts: int, sys_ts: int):
        """不晚于 ``date`` 最新生效、且系统已知（recorded_at <= sys_ts）的中间牌价。"""
        key = ("fx", base, quote, date_ts, sys_ts)
        memo = self._memo()
        if key in memo:
            return memo[key]
        index = self.cached("fx", self._load_fx_rates)
        best = None
        best_key = None
        for row in index.get((base, quote), ()):
            if row["effective_date_ts"] > date_ts or row["recorded_at_ts"] > sys_ts:
                continue
            candidate_key = (row["effective_date_ts"], row["recorded_at_ts"], row["id"])
            if best_key is None or candidate_key > best_key:
                best_key = candidate_key
                best = row
        memo[key] = best
        return best

    # ------------------------------------------------------------------ 门店过户
    @staticmethod
    def _load_transfers(conn):
        rows = conn.execute(
            "SELECT transfer_id, store_id, old_merchant_id, new_merchant_id, transfer_mode,"
            " effective_from, effective_from_ts, recorded_at, recorded_at_ts"
            " FROM store_transfers ORDER BY effective_from_ts, recorded_at_ts, transfer_id"
        ).fetchall()
        index: dict[str, list[dict]] = {}
        for row in rows:
            index.setdefault(row["store_id"], []).append(dict(row))
        return index

    def transfers_for_store(self, store_id: str) -> list[dict]:
        return self.cached("transfers", self._load_transfers).get(store_id, [])

    def transfer_at(self, store_id: str, at_ts: int, sys_ts: int):
        """该门店在业务时点 ``at_ts`` 已生效且系统已知的最新过户记录。"""
        best = None
        for item in self.transfers_for_store(store_id):
            if item["effective_from_ts"] > at_ts or item["recorded_at_ts"] > sys_ts:
                continue
            if best is None or (item["effective_from_ts"], item["recorded_at_ts"]) > (
                best["effective_from_ts"], best["recorded_at_ts"]
            ):
                best = item
        return best

    @staticmethod
    def get_transfer(conn, transfer_id: str):
        return conn.execute("SELECT * FROM store_transfers WHERE transfer_id = ?", (transfer_id,)).fetchone()

    @staticmethod
    def reassign_pending_merchant(conn, store_id: str, new_merchant_id: str, recorded_ts: int) -> int:
        """承债过户：把该门店名下尚未释放的在途担保款（商家部分）改由新商家承接。"""
        entries = conn.execute(
            "SELECT id, merchant_id FROM ledger_entries WHERE store_id = ? AND released_at_ts IS NULL"
            " AND needs_release = 1 AND merchant_id IS NOT NULL",
            (store_id,),
        ).fetchall()
        if not entries:
            return 0
        refs = [int(row["id"]) for row in entries]
        merchants = {row["merchant_id"] for row in entries}
        placeholders = ",".join("?" for _ in refs)
        targets = [
            int(row["id"])
            for row in conn.execute(
                f"SELECT id, entity_id FROM postings WHERE entry_ref IN ({placeholders})", refs
            ).fetchall()
            if row["entity_id"] in merchants
        ]
        if targets:
            conn.executemany(
                "UPDATE postings SET entity_id = ? WHERE id = ?",
                [(new_merchant_id, posting_id) for posting_id in targets],
            )
        return len(refs)

    # ------------------------------------------------------------------ 提现
    @staticmethod
    def get_withdrawal(conn, withdrawal_id: str):
        return conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()

    @staticmethod
    def withdrawal_totals(conn, entity_id: str, currency: str, as_of_ts: int):
        """提现中本金与已提现本金（按对账/退汇时间做双时间线还原）。"""
        row = conn.execute(
            "SELECT"
            " COALESCE(SUM(CASE WHEN (reconciled_at_ts IS NULL OR reconciled_at_ts > ?)"
            "   AND (returned_at_ts IS NULL OR returned_at_ts > ?) THEN amount_micro END), 0) AS pending,"
            " COALESCE(SUM(CASE WHEN reconciled_at_ts IS NOT NULL AND reconciled_at_ts <= ?"
            "   AND (returned_at_ts IS NULL OR returned_at_ts > ?) THEN amount_micro END), 0) AS withdrawn"
            " FROM withdrawals WHERE entity_id = ? AND currency = ? AND recorded_at_ts <= ?",
            (as_of_ts, as_of_ts, as_of_ts, as_of_ts, entity_id, currency, as_of_ts),
        ).fetchone()
        return int(row["pending"]), int(row["withdrawn"])

    @staticmethod
    def pending_withdrawals(conn, entity_id: str, payout_currency: str):
        return conn.execute(
            "SELECT withdrawal_id, payout_micro, requested_at_ts FROM withdrawals"
            " WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'"
            " ORDER BY requested_at_ts, withdrawal_id",
            (entity_id, payout_currency),
        ).fetchall()

    @staticmethod
    def mark_withdrawals_reconciled(conn, withdrawal_ids, ts: int) -> None:
        if not withdrawal_ids:
            return
        conn.executemany(
            "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at_ts = ? WHERE withdrawal_id = ?",
            [(ts, wid) for wid in withdrawal_ids],
        )

    # ------------------------------------------------------------------ 银行回单与退汇
    @staticmethod
    def get_statement(conn, bank_txn_id: str):
        return conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id = ?", (bank_txn_id,)).fetchone()

    @staticmethod
    def unmatched_statements(conn, entity_id: str, payout_currency: str):
        return conn.execute(
            "SELECT * FROM bank_statements WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED'"
            " ORDER BY paid_at_ts, bank_txn_id",
            (entity_id, payout_currency),
        ).fetchall()

    @staticmethod
    def update_statement(conn, bank_txn_id: str, status: str, matched_ids) -> None:
        conn.execute(
            "UPDATE bank_statements SET status = ?, matched_withdrawal_ids = ? WHERE bank_txn_id = ?",
            (status, json.dumps(list(matched_ids or [])), bank_txn_id),
        )

    @staticmethod
    def get_return(conn, return_id: str):
        return conn.execute("SELECT * FROM bank_returns WHERE return_id = ?", (return_id,)).fetchone()

    # ------------------------------------------------------------------ 会计期间
    @staticmethod
    def is_period_closed(conn, country: str, period: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM closed_periods WHERE country = ? AND period = ?", (country, period)
        ).fetchone()
        return row is not None

    @staticmethod
    def period_entries(conn, country: str, period: str):
        return conn.execute(
            "SELECT * FROM ledger_entries WHERE country = ? AND period = ? ORDER BY id",
            (country, period),
        ).fetchall()

    @staticmethod
    def period_entry_counts(conn, country: str, as_of_ts: int):
        return conn.execute(
            "SELECT period, COUNT(*) AS n FROM ledger_entries WHERE country = ? AND recorded_at_ts <= ?"
            " GROUP BY period ORDER BY period",
            (country, as_of_ts),
        ).fetchall()

    @staticmethod
    def closed_periods(conn, country: str, as_of_ts: int):
        return conn.execute(
            "SELECT period, closed_at, closed_at_ts, entry_count FROM closed_periods"
            " WHERE country = ? AND recorded_at_ts <= ? ORDER BY period",
            (country, as_of_ts),
        ).fetchall()

    # ------------------------------------------------------------------ 年度返点重算
    @staticmethod
    def get_recalc(conn, recalc_id: str):
        return conn.execute("SELECT * FROM rebate_recalcs WHERE recalc_id = ?", (recalc_id,)).fetchone()

    @staticmethod
    def accruals_for_year(conn, country: str, year: int):
        """该国该年度的佣金计提与历史调整项。

        月度阶梯清算（#25）的调整落在自然月内；年度返点重算（#37）的调整与返点落在
        「最早可用未关账期间」，因此额外用 ``recalc_year`` 归集，避免跨期重复记账。
        """
        return conn.execute(
            "SELECT * FROM commission_accruals WHERE country = ?"
            " AND (period LIKE ? OR recalc_year = ?) ORDER BY merchant_id, period, id",
            (country, f"{year:04d}-%", year),
        ).fetchall()

    @staticmethod
    def rebate_totals(conn, merchant_id: str, currency: str, year: int):
        row = conn.execute(
            "SELECT COALESCE(SUM(platform_micro), 0) AS platform, COALESCE(SUM(agent_micro), 0) AS agent"
            " FROM commission_accruals WHERE merchant_id = ? AND currency = ? AND kind = 'REBATE'"
            " AND recalc_year = ?",
            (merchant_id, currency, year),
        ).fetchone()
        return int(row["platform"]), int(row["agent"])

    # ------------------------------------------------------------------ 审计快照
    @staticmethod
    def snapshot_orders(conn, as_of_ts: int):
        return conn.execute(
            "SELECT order_id, country, store_id, status, funds_stage, settlement_currency, recorded_at_ts"
            " FROM orders WHERE recorded_at_ts <= ? ORDER BY order_id",
            (as_of_ts,),
        ).fetchall()

    @staticmethod
    def snapshot_ledger(conn, as_of_ts: int):
        return conn.execute(
            "SELECT * FROM ledger_entries WHERE recorded_at_ts <= ? ORDER BY id", (as_of_ts,)
        ).fetchall()

    @staticmethod
    def snapshot_entities(conn, as_of_ts: int):
        return conn.execute(
            "SELECT DISTINCT entity_id, currency FROM postings WHERE recorded_at_ts <= ?"
            " ORDER BY entity_id, currency",
            (as_of_ts,),
        ).fetchall()

    @staticmethod
    def snapshot_withdrawals(conn, as_of_ts: int):
        return conn.execute(
            "SELECT * FROM withdrawals WHERE recorded_at_ts <= ? ORDER BY withdrawal_id", (as_of_ts,)
        ).fetchall()

    @staticmethod
    def snapshot_statements(conn, as_of_ts: int):
        return conn.execute(
            "SELECT * FROM bank_statements WHERE recorded_at_ts <= ? ORDER BY bank_txn_id", (as_of_ts,)
        ).fetchall()

    @staticmethod
    def snapshot_campaigns(conn):
        return conn.execute("SELECT DISTINCT campaign_id FROM campaigns ORDER BY campaign_id").fetchall()

    @staticmethod
    def snapshot_closed_periods(conn, as_of_ts: int):
        return conn.execute(
            "SELECT country, period, closed_at FROM closed_periods WHERE recorded_at_ts <= ?"
            " ORDER BY country, period",
            (as_of_ts,),
        ).fetchall()

    @staticmethod
    def snapshot_pending_events(conn, as_of_ts: int):
        return conn.execute(
            "SELECT order_id, event_id, event_type, recorded_at_ts FROM order_events"
            " WHERE applied_at_ts IS NULL AND recorded_at_ts <= ? ORDER BY id",
            (as_of_ts,),
        ).fetchall()

    @staticmethod
    def snapshot_pending_refunds(conn, as_of_ts: int):
        return conn.execute(
            "SELECT order_id, refund_id, reason, recorded_at_ts FROM refunds"
            " WHERE applied_at_ts IS NULL AND recorded_at_ts <= ? ORDER BY id",
            (as_of_ts,),
        ).fetchall()
