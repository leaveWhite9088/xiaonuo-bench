# -*- coding: utf-8 -*-
"""全球资金司库服务：汇率牌价点差、双模式门店并购过户、提现风控、银行回单自动凑单对账与退汇冲正。"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import json
from typing import Any

from db import DatabaseManager, check_stage_fault
from ledger_service import apply_balance_delta, query_entity_pools, record_ledger_entry
from money import (
    MAX_TS_US,
    ONE,
    ValidationError,
    ZERO,
    fmt_dec,
    fmt_money,
    fmt_rate,
    json_dumps,
    now_utc,
    parse_iso,
    period_of_iso,
    q,
    quant_unit,
    to_dec,
)
from org_service import resolve_lineage, resolve_org_node, resolve_rider
from rule_service import resolve_currency_decimals

BPS_DENOM = Decimal("10000")
VALID_TRANSFER_MODES = {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}


def _d(raw: Any) -> Decimal:
    return ZERO if raw is None or raw == "" else to_dec(raw, "treasury_amount")


def resolve_fx_rate(
    conn,
    base_currency: str,
    quote_currency: str,
    on_date: str,
    as_of_us: int | None = None,
) -> dict[str, Any] | None:
    """查询不晚于 on_date 且已记录的最新汇率牌价与换汇点差。"""
    base = base_currency.strip().upper()
    quote = quote_currency.strip().upper()
    if base == quote:
        return {
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": on_date,
            "rate": ONE,
            "spread_bps": ZERO,
            "effective_rate": ONE,
        }
    rec = MAX_TS_US if as_of_us is None else as_of_us
    row = conn.execute(
        """
        SELECT base_currency, quote_currency, effective_date, rate, spread_bps
        FROM fx_rates
        WHERE base_currency=? AND quote_currency=?
          AND effective_date <= ?
          AND recorded_at_us <= ?
        ORDER BY effective_date DESC, recorded_at_us DESC, seq DESC
        LIMIT 1
        """,
        (base, quote, on_date, rec),
    ).fetchone()
    if row is not None:
        rate = _d(row["rate"])
        spread = _d(row["spread_bps"])
        eff = rate * (ONE - spread / BPS_DENOM)
        return {
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": str(row["effective_date"]),
            "rate": rate,
            "spread_bps": spread,
            "effective_rate": eff,
        }
    # 尝试反向货币对取倒数
    inv = conn.execute(
        """
        SELECT effective_date, rate, spread_bps
        FROM fx_rates
        WHERE base_currency=? AND quote_currency=?
          AND effective_date <= ?
          AND recorded_at_us <= ?
        ORDER BY effective_date DESC, recorded_at_us DESC, seq DESC
        LIMIT 1
        """,
        (quote, base, on_date, rec),
    ).fetchone()
    if inv is not None:
        inv_rate = _d(inv["rate"])
        if inv_rate > ZERO:
            rate = (ONE / inv_rate).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
            spread = _d(inv["spread_bps"])
            eff = rate * (ONE - spread / BPS_DENOM)
            return {
                "base_currency": base,
                "quote_currency": quote,
                "effective_date": str(inv["effective_date"]),
                "rate": rate,
                "spread_bps": spread,
                "effective_rate": eff,
            }
    return None


def resolve_effective_order_owner(
    conn,
    store_id: str,
    ordered_at_us: int,
    orig_merchant_id: str | None,
    orig_agent_id: str | None,
    event_at_us: int,
    *,
    as_of_us: int | None = None,
) -> tuple[str | None, str | None]:
    """按双模式过户规则解析历史订单在指定事件时刻的责任归属 (merchant_id, agent_id)。"""
    rec = MAX_TS_US if as_of_us is None else as_of_us
    transfers = conn.execute(
        """
        SELECT old_merchant_id, new_merchant_id, new_agent_id, transfer_mode, effective_from_us
        FROM store_transfers
        WHERE store_id=?
          AND effective_from_us > ?
          AND effective_from_us <= ?
          AND recorded_at_us <= ?
        ORDER BY effective_from_us ASC, seq ASC
        """,
        (store_id, ordered_at_us, event_at_us, rec),
    ).fetchall()
    cur_m = orig_merchant_id
    cur_a = orig_agent_id
    for trf in transfers:
        mode = str(trf["transfer_mode"])
        if mode == "ASSUME_LIABILITIES":
            if trf["old_merchant_id"] is None or trf["old_merchant_id"] == cur_m:
                cur_m = str(trf["new_merchant_id"])
                cur_a = trf["new_agent_id"]
        else:
            # CLEAN_CUTOFF 切割后，该历史单不再随后续并购转移
            break
    return cur_m, cur_a


def _to_minor_units(amount: Decimal, decimals: int) -> int:
    scale = Decimal(10) ** max(0, decimals)
    return int((amount * scale).to_integral_value(rounding=ROUND_HALF_UP))


def _find_subset_sum_ids(candidates: list[tuple[str, int]], target_units: int) -> list[str] | None:
    """在整数最小货币单位空间精确查找子集和等于 target_units 的提现单（优先早申请的单子）。"""
    if target_units <= 0 or not candidates:
        return None
    # 快速单笔命中（按申请时间最早优先）
    for wid, amt in candidates:
        if amt == target_units:
            return [wid]
    # 过滤掉金额超过目标值的候选
    filtered = [(wid, amt) for wid, amt in candidates if 0 < amt <= target_units]
    if not filtered:
        return None
    if sum(amt for _, amt in filtered) < target_units:
        return None

    # 动态规划字典：reachable_sum -> 达成该和的首个最优路径
    dp: dict[int, list[str]] = {0: []}
    for wid, amt in filtered:
        for cur_sum, path in list(dp.items()):
            nxt = cur_sum + amt
            if nxt == target_units:
                return path + [wid]
            if nxt < target_units and nxt not in dp:
                dp[nxt] = path + [wid]
    return None


def _reconcile_withdrawals_in_tx(conn, w_rows: list[Any], rec_us: int) -> list[str]:
    matched_ids: list[str] = []
    for w in w_rows:
        wid = str(w["withdrawal_id"])
        amt = _d(w["amount"])
        ccy = str(w["currency"])
        eid = str(w["entity_id"])
        conn.execute(
            "UPDATE withdrawals SET status='RECONCILED', reconciled_at_us=? WHERE withdrawal_id=?",
            (rec_us, wid),
        )
        apply_balance_delta(
            conn,
            eid,
            ccy,
            pending_withdrawal_delta=-amt,
            withdrawn_delta=amt,
            event_type="WITHDRAWAL_RECONCILED",
            ref_id=wid,
            recorded_at_us=rec_us,
        )
        matched_ids.append(wid)
    return matched_ids


def _try_match_statement_in_tx(conn, stmt_row, rec_us: int) -> tuple[str, list[str]]:
    stmt_id = str(stmt_row["bank_txn_id"])
    entity_id = str(stmt_row["entity_id"])
    ccy = str(stmt_row["currency"])
    dec = int(stmt_row["currency_decimals"])
    target_total = q(_d(stmt_row["paid_amount"]) + _d(stmt_row["bank_fee"]), dec)
    req_ids = json.loads(stmt_row["withdrawal_ids_json"] or "[]")

    if req_ids:
        placeholders = ",".join("?" for _ in req_ids)
        w_rows = conn.execute(
            f"SELECT * FROM withdrawals WHERE withdrawal_id IN ({placeholders})",
            tuple(req_ids),
        ).fetchall()
        found_map = {str(w["withdrawal_id"]): w for w in w_rows}
        # 若有任意指定提现单尚未到达，则暂存 UNMATCHED 等待乱序到达后自动重配
        if len(found_map) < len(set(req_ids)):
            return "UNMATCHED", []
        ordered = [found_map[wid] for wid in dict.fromkeys(req_ids)]
        if any(str(w["status"]) != "PENDING" or str(w["payout_currency"]) != ccy for w in ordered):
            conn.execute(
                "UPDATE bank_statements SET status='MISMATCH', matched_withdrawal_ids_json='[]' WHERE bank_txn_id=?",
                (stmt_id,),
            )
            return "MISMATCH", []
        sum_payout = sum((_d(w["payout_amount"]) for w in ordered), ZERO)
        if q(sum_payout, dec) == target_total:
            matched = _reconcile_withdrawals_in_tx(conn, ordered, rec_us)
            conn.execute(
                "UPDATE bank_statements SET status='MATCHED', matched_withdrawal_ids_json=? WHERE bank_txn_id=?",
                (json_dumps(matched), stmt_id),
            )
            return "MATCHED", matched
        conn.execute(
            "UPDATE bank_statements SET status='MISMATCH', matched_withdrawal_ids_json='[]' WHERE bank_txn_id=?",
            (stmt_id,),
        )
        return "MISMATCH", []

    # 无指定 withdrawal_ids：自动在同主体同打款币种 PENDING 提现单中凑单匹配
    cand_rows = conn.execute(
        """
        SELECT * FROM withdrawals
        WHERE entity_id=? AND payout_currency=? AND status='PENDING'
        ORDER BY requested_at_us ASC, seq ASC
        """,
        (entity_id, ccy),
    ).fetchall()
    by_id = {str(w["withdrawal_id"]): w for w in cand_rows}
    candidates = [(str(w["withdrawal_id"]), _to_minor_units(_d(w["payout_amount"]), dec)) for w in cand_rows]
    target_units = _to_minor_units(target_total, dec)
    picked = _find_subset_sum_ids(candidates, target_units)
    if picked is not None:
        matched = _reconcile_withdrawals_in_tx(conn, [by_id[wid] for wid in picked], rec_us)
        conn.execute(
            "UPDATE bank_statements SET status='MATCHED', matched_withdrawal_ids_json=? WHERE bank_txn_id=?",
            (json_dumps(matched), stmt_id),
        )
        return "MATCHED", matched

    conn.execute(
        "UPDATE bank_statements SET status='UNMATCHED', matched_withdrawal_ids_json='[]' WHERE bank_txn_id=?",
        (stmt_id,),
    )
    return "UNMATCHED", []


class TreasuryService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def upsert_fx_rate(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            base = str(payload.get("base_currency") or "").strip().upper()
            quote = str(payload.get("quote_currency") or "").strip().upper()
            eff_date = str(payload.get("effective_date") or "").strip()
            if not base or not quote or len(eff_date) != 10:
                raise ValidationError("base_currency, quote_currency, effective_date(YYYY-MM-DD) 不能为空或格式非法")
            rate = to_dec(payload.get("rate"), "rate")
            if rate <= ZERO:
                raise ValidationError("rate 必须大于 0")
            spread_bps = to_dec(payload.get("spread_bps", 0), "spread_bps")
            if spread_bps < ZERO or spread_bps >= BPS_DENOM:
                raise ValidationError("spread_bps 必须在 [0, 10000) 之间")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = parse_iso(f"{eff_date}T00:00:00Z", "recorded_at")
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO fx_rates(
                    base_currency, quote_currency, effective_date,
                    rate, spread_bps, recorded_at, recorded_at_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(base_currency, quote_currency, effective_date, recorded_at_us) DO UPDATE SET
                    rate=excluded.rate,
                    spread_bps=excluded.spread_bps
                """,
                (base, quote, eff_date, fmt_dec(rate), fmt_dec(spread_bps), rec_iso, rec_us),
            )
        return 200, {
            "ok": True,
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": eff_date,
        }

    def get_fx_quote(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        base = str(query.get("base") or "").strip().upper()
        quote = str(query.get("quote") or "").strip().upper()
        on_date = str(query.get("date") or "").strip()
        if not base or not quote or not on_date:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": "缺少 base, quote 或 date 参数"}
        try:
            _, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        conn = self.db.connect()
        try:
            fx = resolve_fx_rate(conn, base, quote, on_date[:10], as_of_us)
            if fx is None:
                return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
            bps = int(fx["spread_bps"]) if fx["spread_bps"] == fx["spread_bps"].to_integral_value() else str(fx["spread_bps"])
            return 200, {
                "ok": True,
                "base_currency": fx["base_currency"],
                "quote_currency": fx["quote_currency"],
                "effective_date": fx["effective_date"],
                "rate": fmt_rate(fx["rate"], 4),
                "spread_bps": bps,
                "effective_rate_after_spread": fmt_rate(fx["effective_rate"], 4),
            }
        finally:
            conn.close()

    def transfer_store(self, store_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            transfer_id = str(payload.get("transfer_id") or "").strip()
            new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
            mode = str(payload.get("transfer_mode") or "").strip().upper()
            if not transfer_id or not new_merchant_id:
                raise ValidationError("transfer_id, new_merchant_id 不能为空")
            if mode not in VALID_TRANSFER_MODES:
                raise ValidationError(f"非法 transfer_mode: {mode}")
            eff_iso, eff_us = parse_iso(payload.get("effective_from"), "effective_from")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = eff_iso, eff_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT * FROM store_transfers WHERE transfer_id=?",
                (transfer_id,),
            ).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True,
                    "transfer_id": transfer_id,
                    "store_id": str(existing["store_id"]),
                    "new_merchant_id": str(existing["new_merchant_id"]),
                    "transfer_mode": str(existing["transfer_mode"]),
                    "duplicate": True,
                }

            store_node = resolve_org_node(conn, store_id, at_us=eff_us - 1) or resolve_org_node(conn, store_id)
            country = str(store_node["country"]) if store_node is not None else "DE"
            old_m, old_a, _ = resolve_lineage(conn, store_id, at_us=eff_us - 1)
            if old_m is None:
                old_m, old_a, _ = resolve_lineage(conn, store_id)
            new_m_node = resolve_org_node(conn, new_merchant_id, at_us=eff_us) or resolve_org_node(conn, new_merchant_id)
            new_a = str(new_m_node["parent_id"]) if (new_m_node is not None and new_m_node["parent_id"]) else old_a

            conn.execute(
                """
                INSERT INTO store_transfers(
                    transfer_id, store_id, old_merchant_id, old_agent_id,
                    new_merchant_id, new_agent_id, transfer_mode,
                    effective_from, effective_from_us, recorded_at, recorded_at_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    transfer_id,
                    store_id,
                    old_m,
                    old_a,
                    new_merchant_id,
                    new_a,
                    mode,
                    eff_iso,
                    eff_us,
                    rec_iso,
                    rec_us,
                ),
            )
            # 同步追加组织树历史版本，使组织查询/新订单/CURRENT 视图立即生效
            conn.execute(
                """
                INSERT INTO org_versions(
                    change_id, node_id, node_type, parent_id, country,
                    effective_from, effective_from_us, recorded_at, recorded_at_us, metadata_json
                ) VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(change_id) DO NOTHING
                """,
                (
                    f"TRF_ORG_{transfer_id}",
                    store_id,
                    new_merchant_id,
                    country,
                    eff_iso,
                    eff_us,
                    rec_iso,
                    rec_us,
                    json_dumps({"transfer_id": transfer_id, "transfer_mode": mode}),
                ),
            )

            if mode == "ASSUME_LIABILITIES":
                pending_orders = conn.execute(
                    """
                    SELECT order_id, settlement_currency,
                           COALESCE(pending_owner_merchant_id, merchant_id_at_occurrence) AS cur_m,
                           COALESCE(pending_owner_agent_id, agent_id_at_occurrence) AS cur_a
                    FROM orders
                    WHERE store_id=? AND funds_stage='PENDING' AND ordered_at_us < ?
                    """,
                    (store_id, eff_us),
                ).fetchall()
                for ord_row in pending_orders:
                    oid = str(ord_row["order_id"])
                    ccy = str(ord_row["settlement_currency"])
                    cur_m = ord_row["cur_m"]
                    cur_a = ord_row["cur_a"]
                    prows = conn.execute(
                        """
                        SELECT merchant_delta, agent_delta
                        FROM ledger_entries
                        WHERE order_id=? AND funds_stage='PENDING'
                        """,
                        (oid,),
                    ).fetchall()
                    m_pend = sum((_d(r["merchant_delta"]) for r in prows), ZERO)
                    a_pend = sum((_d(r["agent_delta"]) for r in prows), ZERO)
                    if cur_m != new_merchant_id and m_pend != ZERO:
                        apply_balance_delta(
                            conn, cur_m, ccy, pending_delta=-m_pend,
                            event_type="TRANSFER_OUT", ref_id=f"{transfer_id}:{oid}", recorded_at_us=rec_us,
                        )
                        apply_balance_delta(
                            conn, new_merchant_id, ccy, pending_delta=m_pend,
                            event_type="TRANSFER_IN", ref_id=f"{transfer_id}:{oid}", recorded_at_us=rec_us,
                        )
                    if cur_a != new_a and new_a and a_pend != ZERO:
                        apply_balance_delta(
                            conn, cur_a, ccy, pending_delta=-a_pend,
                            event_type="TRANSFER_OUT", ref_id=f"{transfer_id}:{oid}", recorded_at_us=rec_us,
                        )
                        apply_balance_delta(
                            conn, new_a, ccy, pending_delta=a_pend,
                            event_type="TRANSFER_IN", ref_id=f"{transfer_id}:{oid}", recorded_at_us=rec_us,
                        )
                    conn.execute(
                        """
                        UPDATE orders
                        SET pending_owner_merchant_id=?, pending_owner_agent_id=?
                        WHERE order_id=?
                        """,
                        (new_merchant_id, new_a, oid),
                    )

        return 200, {
            "ok": True,
            "transfer_id": transfer_id,
            "store_id": store_id,
            "new_merchant_id": new_merchant_id,
            "transfer_mode": mode,
        }

    def request_withdrawal(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            wid = str(payload.get("withdrawal_id") or "").strip()
            entity_id = str(payload.get("entity_id") or "").strip()
            ccy = str(payload.get("currency") or "").strip().upper()
            payout_raw = payload.get("payout_currency")
            payout_ccy = str(payout_raw).strip().upper() if payout_raw and str(payout_raw).strip() else ccy
            if not wid or not entity_id or not ccy:
                raise ValidationError("withdrawal_id, entity_id, currency 不能为空")
            amount = to_dec(payload.get("amount"), "amount")
            if amount <= ZERO:
                raise ValidationError("提现金额必须大于 0")
            req_iso, req_us = parse_iso(payload.get("requested_at"), "requested_at")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = req_iso, req_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (wid,)).fetchone()
            if existing is not None:
                dec = int(existing["currency_decimals"])
                pdec = int(existing["payout_decimals"])
                return 200, {
                    "ok": True,
                    "withdrawal_id": wid,
                    "duplicate": True,
                    "status": str(existing["status"]),
                    "amount": fmt_money(_d(existing["amount"]), dec),
                    "currency": str(existing["currency"]),
                    "payout_currency": str(existing["payout_currency"]),
                    "payout_amount": fmt_money(_d(existing["payout_amount"]), pdec),
                }

            dec = resolve_currency_decimals(conn, ccy)
            pdec = resolve_currency_decimals(conn, payout_ccy)
            amt_q = q(amount, dec)

            pools = query_entity_pools(conn, entity_id, ccy, None)
            if pools["debt_balance"] > ZERO:
                return 409, {"ok": False, "error": "DEBT_OUTSTANDING", "debt_balance": fmt_money(pools["debt_balance"], dec)}
            available = max(
                ZERO,
                pools["settled_balance"] - pools["frozen_balance"] - pools["withdrawn_total"] - pools["pending_withdrawal"],
            )
            if amt_q > available:
                return 409, {
                    "ok": False,
                    "error": "INSUFFICIENT_AVAILABLE_BALANCE",
                    "available_balance": fmt_money(available, dec),
                }

            if payout_ccy != ccy:
                fx = resolve_fx_rate(conn, ccy, payout_ccy, req_iso[:10], rec_us)
                if fx is None:
                    return 409, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
                fx_rate = fx["rate"]
                spread_bps = fx["spread_bps"]
                eff_rate = fx["effective_rate"]
                payout_amt = q(amt_q * eff_rate, pdec)
            else:
                fx_rate = ONE
                spread_bps = ZERO
                eff_rate = ONE
                payout_amt = q(amt_q, pdec)

            node = resolve_org_node(conn, entity_id)
            if node is not None:
                country = str(node["country"])
            else:
                rider = resolve_rider(conn, entity_id)
                country = str(rider["country"]) if rider.get("country") else "DE"

            conn.execute(
                """
                INSERT INTO withdrawals(
                    withdrawal_id, entity_id, country, amount, currency, currency_decimals,
                    payout_currency, payout_decimals, fx_rate_used, spread_bps_used,
                    effective_rate, payout_amount, status,
                    requested_at, requested_at_us, recorded_at, recorded_at_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)
                """,
                (
                    wid,
                    entity_id,
                    country,
                    fmt_dec(amt_q),
                    ccy,
                    dec,
                    payout_ccy,
                    pdec,
                    fmt_rate(fx_rate, 4),
                    fmt_dec(spread_bps),
                    fmt_rate(eff_rate, 4),
                    fmt_dec(payout_amt),
                    req_iso,
                    req_us,
                    rec_iso,
                    rec_us,
                ),
            )
            apply_balance_delta(
                conn,
                entity_id,
                ccy,
                pending_withdrawal_delta=amt_q,
                event_type="WITHDRAWAL_REQUEST",
                ref_id=wid,
                recorded_at_us=rec_us,
            )

            # 自动重配此前乱序暂存的 UNMATCHED 银行回单
            unmatched_stmts = conn.execute(
                """
                SELECT * FROM bank_statements
                WHERE entity_id=? AND currency=? AND status='UNMATCHED'
                ORDER BY seq ASC
                """,
                (entity_id, payout_ccy),
            ).fetchall()
            for stmt in unmatched_stmts:
                _try_match_statement_in_tx(conn, stmt, rec_us)

            cur_wd = conn.execute("SELECT status FROM withdrawals WHERE withdrawal_id=?", (wid,)).fetchone()
            cur_status = str(cur_wd["status"]) if cur_wd is not None else "PENDING"

        return 200, {
            "ok": True,
            "withdrawal_id": wid,
            "duplicate": False,
            "status": cur_status,
            "amount": fmt_money(amt_q, dec),
            "currency": ccy,
            "payout_currency": payout_ccy,
            "payout_amount": fmt_money(payout_amt, pdec),
        }

    def _process_single_statement(self, conn, batch_id: str, stmt: dict[str, Any], rec_iso: str, rec_us: int) -> dict[str, Any]:
        bank_txn_id = str(stmt.get("bank_txn_id") or "").strip()
        entity_id = str(stmt.get("entity_id") or "").strip()
        ccy = str(stmt.get("currency") or "").strip().upper()
        if not bank_txn_id or not entity_id or not ccy:
            raise ValidationError("bank_txn_id, entity_id, currency 不能为空")
        paid_amount = to_dec(stmt.get("paid_amount"), "paid_amount")
        bank_fee = to_dec(stmt.get("bank_fee", "0"), "bank_fee")
        if paid_amount < ZERO or bank_fee < ZERO:
            raise ValidationError("paid_amount 与 bank_fee 不能为负")
        paid_iso, paid_us = parse_iso(stmt.get("paid_at"), "paid_at")
        raw_wids = stmt.get("withdrawal_ids") or []
        if not isinstance(raw_wids, list):
            raise ValidationError("withdrawal_ids 必须为数组")
        wids = [str(x).strip() for x in raw_wids if str(x).strip()]

        existing = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id=?", (bank_txn_id,)).fetchone()
        if existing is not None:
            cur_st = str(existing["status"])
            if cur_st == "MATCHED":
                return {
                    "bank_txn_id": bank_txn_id,
                    "status": cur_st,
                    "matched_withdrawal_ids": json.loads(existing["matched_withdrawal_ids_json"] or "[]"),
                }
            st_status, matched = _try_match_statement_in_tx(conn, existing, rec_us)
            return {"bank_txn_id": bank_txn_id, "status": st_status, "matched_withdrawal_ids": matched}

        dec = resolve_currency_decimals(conn, ccy)
        conn.execute(
            """
            INSERT INTO bank_statements(
                bank_txn_id, batch_id, entity_id, currency, currency_decimals,
                paid_amount, bank_fee, paid_at, paid_at_us, recorded_at, recorded_at_us,
                withdrawal_ids_json, matched_withdrawal_ids_json, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', 'UNMATCHED')
            """,
            (
                bank_txn_id,
                batch_id,
                entity_id,
                ccy,
                dec,
                fmt_dec(q(paid_amount, dec)),
                fmt_dec(q(bank_fee, dec)),
                paid_iso,
                paid_us,
                rec_iso,
                rec_us,
                json_dumps(wids),
            ),
        )
        stmt_row = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id=?", (bank_txn_id,)).fetchone()
        st_status, matched = _try_match_statement_in_tx(conn, stmt_row, rec_us)
        return {"bank_txn_id": bank_txn_id, "status": st_status, "matched_withdrawal_ids": matched}

    def reconcile_bank_statements(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            batch_id = str(payload.get("batch_id") or "").strip()
            atomic = bool(payload.get("atomic", True))
            statements = payload.get("statements")
            if not batch_id or not isinstance(statements, list):
                raise ValidationError("batch_id 与 statements 数组不能为空")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = now_utc()
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        if atomic:
            try:
                with self.db.transaction(immediate=True) as conn:
                    results = []
                    for idx, stmt in enumerate(statements):
                        results.append(self._process_single_statement(conn, batch_id, stmt, rec_iso, rec_us))
                        if idx == 0:
                            check_stage_fault("FAIL_MID_RECONCILE")
                return 200, {"ok": True, "batch_id": batch_id, "results": results}
            except ValidationError as exc:
                return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        results = []
        for stmt in statements:
            try:
                with self.db.transaction(immediate=True) as conn:
                    results.append(self._process_single_statement(conn, batch_id, stmt, rec_iso, rec_us))
            except ValidationError as exc:
                results.append(
                    {
                        "bank_txn_id": stmt.get("bank_txn_id") if isinstance(stmt, dict) else None,
                        "status": "ERROR",
                        "error": str(exc),
                        "matched_withdrawal_ids": [],
                    }
                )
        return 200, {"ok": True, "batch_id": batch_id, "results": results}

    def bank_return(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            return_id = str(payload.get("return_id") or "").strip()
            wid = str(payload.get("withdrawal_id") or "").strip()
            reason = str(payload.get("reason") or "")
            if not return_id or not wid:
                raise ValidationError("return_id, withdrawal_id 不能为空")
            return_fee = to_dec(payload.get("return_fee", "0"), "return_fee")
            if return_fee < ZERO:
                raise ValidationError("return_fee 不能为负")
            ret_iso, ret_us = parse_iso(payload.get("returned_at"), "returned_at")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = ret_iso, ret_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM bank_returns WHERE return_id=?", (return_id,)).fetchone()
            if existing is not None:
                wd_row = conn.execute("SELECT currency_decimals FROM withdrawals WHERE withdrawal_id=?", (wid,)).fetchone()
                dec = int(wd_row["currency_decimals"]) if wd_row is not None else 2
                return 200, {
                    "ok": True,
                    "return_id": return_id,
                    "withdrawal_id": str(existing["withdrawal_id"]),
                    "status": "RETURNED",
                    "return_fee": fmt_money(_d(existing["return_fee"]), dec),
                    "duplicate": True,
                }

            wd = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (wid,)).fetchone()
            if wd is None:
                return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}
            dec = int(wd["currency_decimals"])
            fee_q = q(return_fee, dec)
            if str(wd["status"]) == "RETURNED":
                return 200, {
                    "ok": True,
                    "return_id": return_id,
                    "withdrawal_id": wid,
                    "status": "RETURNED",
                    "return_fee": fmt_money(fee_q, dec),
                    "duplicate": True,
                }

            entity_id = str(wd["entity_id"])
            ccy = str(wd["currency"])
            amt = _d(wd["amount"])
            country = str(wd["country"])
            prev_status = str(wd["status"])

            # 退回原币本金（释放 pending_withdrawal 或扣减 withdrawn_total，不重复增加 settled_balance）
            if prev_status == "PENDING":
                apply_balance_delta(
                    conn, entity_id, ccy, pending_withdrawal_delta=-amt,
                    event_type="BANK_RETURN_PRINCIPAL", ref_id=return_id, recorded_at_us=rec_us,
                )
            elif prev_status == "RECONCILED":
                apply_balance_delta(
                    conn, entity_id, ccy, withdrawn_delta=-amt,
                    event_type="BANK_RETURN_PRINCIPAL", ref_id=return_id, recorded_at_us=rec_us,
                )

            node = resolve_org_node(conn, entity_id)
            ntype = str(node["node_type"]) if node is not None else None
            merchant_id = entity_id if ntype in ("MERCHANT", "STORE") else None
            agent_id = entity_id if ntype == "AGENT" else None
            rider_id = entity_id if ntype is None else None
            if merchant_id is not None:
                _, agent_id, _ = resolve_lineage(conn, merchant_id, at_us=ret_us)

            entry_id, _, _ = record_ledger_entry(
                conn,
                order_id=wid,
                entry_type="BANK_RETURN_FEE",
                period=period_of_iso(ret_iso),
                currency=ccy,
                decimals=dec,
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=rider_id,
                merchant_delta=-fee_q if merchant_id is not None else ZERO,
                platform_delta=ZERO,
                agent_delta=-fee_q if (agent_id is not None and merchant_id is None) else ZERO,
                rider_delta=-fee_q if rider_id is not None else ZERO,
                tax_delta=ZERO,
                customer_cash_delta=-fee_q,
                funds_stage="RELEASED",
                occurred_at=ret_iso,
                occurred_at_us=ret_us,
                recorded_at=rec_iso,
                recorded_at_us=rec_us,
                explanation=f"Bank return fee ({reason})" if reason else "Bank return fee",
                source_event_id=return_id,
                country=country,
            )

            conn.execute(
                "UPDATE withdrawals SET status='RETURNED', returned_at_us=? WHERE withdrawal_id=?",
                (rec_us, wid),
            )
            conn.execute(
                """
                INSERT INTO bank_returns(
                    return_id, withdrawal_id, return_fee, reason,
                    returned_at, returned_at_us, recorded_at, recorded_at_us, entry_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (return_id, wid, fmt_dec(fee_q), reason, ret_iso, ret_us, rec_iso, rec_us, entry_id),
            )

        return 200, {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": wid,
            "status": "RETURNED",
            "return_fee": fmt_money(fee_q, dec),
        }
