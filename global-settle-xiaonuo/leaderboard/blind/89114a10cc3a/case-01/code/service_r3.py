# -*- coding: utf-8 -*-
"""Round 3 终局增量：汇率牌价与点差、门店并购过户（双模式）、多主体提现风控、
银行回单容差/凑单对账与退汇冲正、会计期间守恒关账与跨期路由、年度返点追溯重算、
全量双时间线审计快照（#29–#38）。

核心机制：
- 期间路由（period routing）：任何业务分录若自然归属月已关账，自动顺延路由至
  该国 max(自然归属月, 系统记录月) 起的第一个未关账（Open）会计月落账；
- 订单粒度资金池（pooled_amount）与账户池严格同步，杜绝负池与凭空核销；
- 双时间线归属：CLEAN_CUTOFF 老订单永远归属发生时商家；ASSUME_LIABILITIES
  在途担保款与过户后新发生事件责任整体切换至承债新商家。
"""
from __future__ import annotations

from decimal import Decimal

from common import json_dumps, json_loads, now_iso
from db import check_stage_fault, get_fault_stage
from money import MoneyError, allocate_proportional, parse_iso, parse_money, period_of, q, qd
from service import ApiError, PLATFORM_ENTITY
from settlement import marginal_commission

TRANSFER_MODES = ("CLEAN_CUTOFF", "ASSUME_LIABILITIES")


def _next_month(period: str) -> str:
    y, m = int(period[:4]), int(period[5:7])
    m += 1
    if m > 12:
        y, m = y + 1, 1
    return f"{y:04d}-{m:02d}"


class R3Features:
    """Round 3 接口实现（依赖 self.db / self.repo / R1/R2 辅助）。"""

    # =====================================================================
    # 内部：期间路由（关账后自动顺延）
    # =====================================================================
    def _route_period(self, conn, country: str | None, natural_period: str,
                      occurred_at_iso: str | None, recorded_at_iso: str | None) -> str:
        """自然归属月已关账时，自动路由至该国第一个未关账会计月。"""
        if not country:
            return natural_period
        rec_p = period_of(parse_iso(recorded_at_iso)) if recorded_at_iso else None
        cand = max(natural_period, rec_p) if rec_p else natural_period
        for _ in range(2400):
            if self.repo.get_closed_period(conn, country, cand) is None:
                return cand
            cand = _next_month(cand)
        return cand

    def _first_open_period(self, conn, country: str, from_period: str) -> str:
        cand = from_period
        for _ in range(2400):
            if self.repo.get_closed_period(conn, country, cand) is None:
                return cand
            cand = _next_month(cand)
        return cand

    # =====================================================================
    # 内部：汇率换算（订单锁定与提现点差）
    # =====================================================================
    def _fx_lookup(self, conn, base: str, quote: str, date_iso: str,
                   recorded_before: str | None = None) -> tuple[Decimal, int] | None:
        """取 (rate, spread_bps)；支持反向牌价倒数换算。"""
        if base == quote:
            return Decimal("1"), 0
        row = self.repo.latest_fx_rate(conn, base, quote, date_iso, recorded_before)
        if row is not None:
            return parse_money(row["rate"]), int(row["spread_bps"] or 0)
        rev = self.repo.latest_fx_rate(conn, quote, base, date_iso, recorded_before)
        if rev is not None and parse_money(rev["rate"]) != 0:
            return Decimal("1") / parse_money(rev["rate"]), int(rev["spread_bps"] or 0)
        return None

    def _resolve_fx_for_order(self, conn, order_currency: str, settle_currency: str,
                              ordered_at_iso: str) -> Decimal:
        """跨境订单未显式传汇率时，锁定不晚于下单日期的最新中间牌价。"""
        got = self._fx_lookup(conn, order_currency, settle_currency, ordered_at_iso[:10])
        if got is None:
            raise ApiError(400, "FX_RATE_UNAVAILABLE",
                           detail=f"{order_currency}->{settle_currency} 在 {ordered_at_iso[:10]}"
                                  f" 前无可用牌价，拒绝建单")
        return got[0]

    # =====================================================================
    # 内部：过户归属（CLEAN_CUTOFF vs ASSUME_LIABILITIES）
    # =====================================================================
    def _merchant_for_new_event(self, conn, order, event_at_iso: str | None) -> tuple[str, str]:
        """过户后新发生事件（退款/争议）的责任商家与代理归属。"""
        if order["store_id"] and event_at_iso:
            t = self.repo.assume_transfer_at(conn, order["store_id"], event_at_iso)
            if t is not None:
                snapshot = self.repo.get_org_snapshot(conn)
                chain = self._org_chain(snapshot, order["store_id"])
                if chain is not None:
                    return chain
        return order["merchant_id"], order["agent_id"]

    # =====================================================================
    # #29 维护汇率牌价与换汇点差
    # =====================================================================
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        base = payload.get("base_currency")
        quote = payload.get("quote_currency")
        date = payload.get("effective_date")
        if not base or not quote or not date:
            raise ApiError(400, "INVALID_REQUEST", detail="base_currency/quote_currency/effective_date 必填")
        try:
            rate = qd(parse_money(payload.get("rate"), "rate"), 4)
            if rate <= 0:
                raise ApiError(400, "INVALID_REQUEST", detail="汇率必须为正数")
            spread = int(parse_money(payload.get("spread_bps", 0), "spread_bps"))
        except (MoneyError, ValueError) as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, f"fx:{base}:{quote}:{date}")
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}
            self.repo.upsert_fx_rate(conn, {
                "base_currency": base, "quote_currency": quote, "effective_date": date,
                "rate": str(rate), "spread_bps": spread,
                "recorded_at": payload.get("recorded_at") or now_iso(),
            })
            resp = {"ok": True, "base_currency": base, "quote_currency": quote,
                    "effective_date": date}
            self.repo.record_event(conn, f"fx:{base}:{quote}:{date}", "fx_upsert", resp, now_iso())
        return 200, resp

    # =====================================================================
    # #30 查询汇率与折后提现牌价
    # =====================================================================
    def fx_quote(self, query: dict[str, str]) -> tuple[int, dict]:
        base = query.get("base")
        quote = query.get("quote")
        date = query.get("date")
        if not base or not quote or not date:
            raise ApiError(400, "INVALID_REQUEST", detail="base/quote/date 参数必填")
        with self.db.transaction(immediate=False) as conn:
            got = self._fx_lookup(conn, base, quote, date)
        if got is None:
            raise ApiError(404, "NOT_FOUND", detail=f"{base}->{quote} 在 {date} 前无牌价")
        rate, spread = got
        eff = qd(rate * (Decimal("1") - Decimal(spread) / Decimal("10000")), 4)
        return 200, {
            "ok": True,
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": date,
            "rate": q(rate, 4),
            "spread_bps": spread,
            "effective_rate_after_spread": q(eff, 4),
        }

    # =====================================================================
    # #31 门店所有权并购过户（双模式）
    # =====================================================================
    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        transfer_id = payload.get("transfer_id")
        new_merchant_id = payload.get("new_merchant_id")
        mode = payload.get("transfer_mode")
        if not transfer_id or not new_merchant_id or mode not in TRANSFER_MODES:
            raise ApiError(400, "INVALID_REQUEST", detail="transfer_id/new_merchant_id/transfer_mode 非法")
        try:
            effective_from = parse_iso(payload.get("effective_from"))
            recorded_at = parse_iso(payload.get("recorded_at")) or effective_from
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        if effective_from is None:
            raise ApiError(400, "INVALID_REQUEST", detail="缺少 effective_from")

        event_key = f"transfer:{transfer_id}"
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, event_key)
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}
            snapshot = self.repo.get_org_snapshot(conn)
            store_row = snapshot.get(store_id)
            if store_row is None or store_row["node_type"] != "STORE":
                raise ApiError(404, "NOT_FOUND", detail=f"门店不存在: {store_id}")
            new_merch = snapshot.get(new_merchant_id)
            if new_merch is None or new_merch["node_type"] != "MERCHANT":
                raise ApiError(404, "NOT_FOUND", detail=f"新商家不存在: {new_merchant_id}")
            new_agent_id = new_merch.get("parent_id")

            stage_fault = get_fault_stage()
            if stage_fault:
                check_stage_fault(stage_fault)

            # 组织树双时态切换：追加新版本节点（current 树从此指向新商家）
            self.repo.insert_org_version(conn, {
                "node_id": store_id,
                "node_type": "STORE",
                "parent_id": new_merchant_id,
                "country": store_row.get("country"),
                "effective_from": payload.get("effective_from"),
                "recorded_at": iso_z3(recorded_at),
                "metadata": {"transfer_id": transfer_id, "transfer_mode": mode},
                "change_id": transfer_id,
            })
            if mode == "ASSUME_LIABILITIES":
                # 承债交割：在途 PENDING 老订单担保款改由新商家承接（账户池同步转移）
                pending_orders = conn.execute(
                    "SELECT * FROM orders WHERE store_id=? AND funds_stage='PENDING' AND released=0",
                    (store_id,),
                ).fetchall()
                for o in pending_orders:
                    pooled = parse_money(o["pooled_amount"] or "0")
                    old_merchant = o["merchant_id"]
                    if old_merchant and pooled > 0:
                        # 原商家池扣减 → 新商家池承接（主体间权益转移，不动总账损益）
                        self.repo._bump_account_field(conn, old_merchant,
                                                      o["settle_currency"] or "EUR",
                                                      "pending_balance", str(pooled), -1)
                        self.repo.credit_pending(conn, new_merchant_id,
                                                 o["settle_currency"] or "EUR", str(pooled))
                    conn.execute(
                        "UPDATE orders SET merchant_id=?, agent_id=?, pooled_amount=? WHERE order_id=?",
                        (new_merchant_id, new_agent_id, str(pooled), o["order_id"]))

            self.repo.insert_transfer(conn, {
                "transfer_id": transfer_id,
                "store_id": store_id,
                "new_merchant_id": new_merchant_id,
                "new_agent_id": new_agent_id,
                "transfer_mode": mode,
                "effective_from": payload.get("effective_from"),
                "recorded_at": iso_z3(recorded_at),
            })
            resp = {"ok": True, "transfer_id": transfer_id, "store_id": store_id,
                    "new_merchant_id": new_merchant_id, "transfer_mode": mode, "duplicate": False}
            self.repo.record_event(conn, event_key, "store_transfer", resp, now_iso())
            return 200, resp

    # =====================================================================
    # #32 发起账户资金提现申请（风控拦截 + 跨币种点差折算）
    # =====================================================================
    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        withdrawal_id = payload.get("withdrawal_id")
        entity_id = payload.get("entity_id")
        currency = payload.get("currency")
        if not withdrawal_id or not entity_id or not currency:
            raise ApiError(400, "INVALID_REQUEST", detail="withdrawal_id/entity_id/currency 必填")
        try:
            amount = qd(parse_money(payload.get("amount", "0"), "amount"), 2)
            requested_at = parse_iso(payload.get("requested_at"))
            recorded_at = parse_iso(payload.get("recorded_at")) or requested_at
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        if amount <= 0:
            raise ApiError(400, "INVALID_REQUEST", detail="提现金额必须为正数")
        payout_currency = payload.get("payout_currency") or currency

        event_key = f"withdrawal:{withdrawal_id}"
        with self.db.transaction() as conn:  # BEGIN IMMEDIATE：并发提现串行化，绝不扣穿
            prev = self.repo.get_processed_event(conn, event_key)
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}
            if self.repo.get_withdrawal(conn, withdrawal_id) is not None:
                w = self.repo.get_withdrawal(conn, withdrawal_id)
                resp = {"ok": True, "withdrawal_id": withdrawal_id, "duplicate": True,
                        "status": w["status"], "amount": w["amount"], "currency": w["currency"],
                        "payout_currency": w["payout_currency"], "payout_amount": w["payout_amount"]}
                self.repo.record_event(conn, event_key, "withdrawal", resp, now_iso())
                return 200, resp

            row = self.repo.get_account(conn, entity_id, currency)
            debt = parse_money(row["debt_balance"] or "0") if row else Decimal("0")
            settled = parse_money(row["settled_balance"] or "0") if row else Decimal("0")
            frozen = parse_money(row["frozen_balance"] or "0") if row else Decimal("0")
            pw = parse_money(row["pending_withdrawal"] or "0") if row else Decimal("0")
            available = max(Decimal("0"), settled - frozen - debt)
            if debt > 0:
                raise ApiError(409, "DEBT_OUTSTANDING", detail="存在未清偿穿仓欠款，拦截提现")
            if amount > available:
                raise ApiError(409, "INSUFFICIENT_AVAILABLE",
                               detail=f"超出可用余额（可用 {available}）")

            # 跨币种点差折算
            if payout_currency == currency:
                payout_amount = amount
                fx_used = "1.0000"
            else:
                got = self._fx_lookup(conn, currency, payout_currency,
                                      iso_date_of(requested_at) if requested_at else now_iso()[:10])
                if got is None:
                    raise ApiError(400, "FX_RATE_UNAVAILABLE",
                                   detail=f"{currency}->{payout_currency} 无可用牌价")
                rate, spread = got
                effective_rate = qd(rate * (Decimal("1") - Decimal(spread) / Decimal("10000")), 6)
                payout_amount = qd(amount * effective_rate, _payout_decimals(payout_currency))
                fx_used = q(effective_rate, 6)

            stage_fault = get_fault_stage()
            if stage_fault:
                check_stage_fault(stage_fault)

            self.repo.insert_withdrawal(conn, {
                "withdrawal_id": withdrawal_id,
                "entity_id": entity_id,
                "amount": str(amount),
                "currency": currency,
                "payout_currency": payout_currency,
                "payout_amount": str(payout_amount),
                "fx_rate_used": fx_used,
                "status": "PENDING",
                "requested_at": iso_z3(requested_at),
                "recorded_at": iso_z3(recorded_at),
            })
            # 原币本金从已结余转出并冻结为提现在途（settled 减、pw 加，等待银行回单核销）
            self.repo._bump_account_field(conn, entity_id, currency, "settled_balance",
                                          str(amount), -1)
            self.repo._bump_account_field(conn, entity_id, currency, "pending_withdrawal",
                                          str(amount), +1)
            resp = {"ok": True, "withdrawal_id": withdrawal_id, "duplicate": False,
                    "status": "PENDING", "amount": str(amount), "currency": currency,
                    "payout_currency": payout_currency, "payout_amount": str(payout_amount)}
            self.repo.record_event(conn, event_key, "withdrawal", resp, now_iso())
            # 新提现单到达后自动重试此前 UNMATCHED 的水单凑单
            self._recheck_unmatched_statements(conn, entity_id, payout_currency)
            return 200, resp

    # =====================================================================
    # 银行水单核销（指定单号核验 / 自动凑单）
    # =====================================================================
    def _reconcile_withdrawals(self, conn, withdrawals: list, ) -> None:
        for w in withdrawals:
            self.repo.update_withdrawal(conn, w["withdrawal_id"], {"status": "RECONCILED"})
            self.repo._bump_account_field(conn, w["entity_id"], w["currency"],
                                          "pending_withdrawal", w["amount"], -1)
            self.repo._bump_account_field(conn, w["entity_id"], w["currency"],
                                          "withdrawn_total", w["amount"], +1)

    def _match_statement(self, conn, stmt: dict) -> tuple[str, list[str]]:
        """返回 (status, matched_ids)。stmt 为已校验金额的水单 dict。"""
        entity_id = stmt["entity_id"]
        currency = stmt["currency"]  # 打款币种
        target = qd(parse_money(stmt["paid_amount"]) + parse_money(stmt.get("bank_fee", "0")), 2)
        requested = stmt.get("_requested_ids") or []

        if requested:
            wd_rows = []
            for wid in requested:
                w = self.repo.get_withdrawal(conn, wid)
                if w is None:
                    return "UNMATCHED", []
                if w["payout_currency"] != currency or w["entity_id"] != entity_id \
                        or w["status"] != "PENDING":
                    return "MISMATCH", []
                wd_rows.append(w)
            total = sum((parse_money(w["payout_amount"]) for w in wd_rows), Decimal("0"))
            if qd(total, 2) == target:
                self._reconcile_withdrawals(conn, wd_rows)
                return "MATCHED", [w["withdrawal_id"] for w in wd_rows]
            return "MISMATCH", []
        # 自动凑单：同主体同打款币种 PENDING 单按申请时间确定性序寻找子集
        pending = self.repo.pending_withdrawals(conn, entity_id, currency)
        hit = _subset_sum([parse_money(w["payout_amount"]) for w in pending], target)
        if hit is None:
            return "UNMATCHED", []
        matched = [pending[i]["withdrawal_id"] for i in hit]
        self._reconcile_withdrawals(conn, [pending[i] for i in hit])
        return "MATCHED", matched

    def _recheck_unmatched_statements(self, conn, entity_id: str, payout_currency: str) -> None:
        for row in self.repo.unmatched_statements(conn, entity_id, payout_currency):
            stmt = {
                "entity_id": row["entity_id"], "currency": row["currency"],
                "paid_amount": row["paid_amount"], "bank_fee": row["bank_fee"],
                "_requested_ids": json_loads(row["matched_ids_json"] or "[]"),
            }
            status, matched = self._match_statement(conn, stmt)
            if status in ("MATCHED", "MISMATCH"):
                self.repo.update_bank_statement(conn, row["bank_txn_id"], {
                    "status": status, "matched_ids_json": json_dumps(matched)})

    # =====================================================================
    # #33 批量导入银行回单核销对账
    # =====================================================================
    def reconcile_bank_statements(self, payload: dict) -> tuple[int, dict]:
        batch_id = payload.get("batch_id")
        statements = payload.get("statements")
        if not batch_id or not isinstance(statements, list):
            raise ApiError(400, "INVALID_REQUEST", detail="batch_id/statements 必填")
        atomic = bool(payload.get("atomic", True))
        recorded_at = parse_iso(payload.get("recorded_at"))

        event_key = f"bank_batch:{batch_id}"
        with self.db.transaction() as conn:  # atomic=true 时单事务整批回滚
            prev = self.repo.get_processed_event(conn, event_key)
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}

            stage_fault = get_fault_stage()
            if stage_fault:
                check_stage_fault(stage_fault)

            results = []
            for s in statements:
                txn_id = s.get("bank_txn_id")
                if not txn_id:
                    raise ApiError(400, "INVALID_REQUEST", detail="bank_txn_id 必填")
                dup = self.repo.get_bank_statement(conn, txn_id)
                if dup is not None:
                    results.append({"bank_txn_id": txn_id, "status": dup["status"],
                                    "matched_withdrawal_ids": json_loads(dup["matched_ids_json"] or "[]")})
                    continue
                try:
                    paid = parse_money(s.get("paid_amount", "0"), "paid_amount")
                    fee = parse_money(s.get("bank_fee", "0"), "bank_fee")
                except MoneyError as e:
                    if atomic:
                        raise ApiError(400, "INVALID_REQUEST", detail=str(e))
                    results.append({"bank_txn_id": txn_id, "status": "UNMATCHED",
                                    "matched_withdrawal_ids": []})
                    continue
                if paid < 0 or fee < 0:
                    if atomic:
                        raise ApiError(400, "INVALID_REQUEST",
                                       detail=f"水单 {txn_id} 金额非法（负数）")
                    results.append({"bank_txn_id": txn_id, "status": "UNMATCHED",
                                    "matched_withdrawal_ids": []})
                    continue
                stmt = {
                    "entity_id": s.get("entity_id"),
                    "currency": s.get("currency"),
                    "paid_amount": str(paid),
                    "bank_fee": str(fee),
                    "_requested_ids": s.get("withdrawal_ids") or [],
                }
                if not stmt["entity_id"] or not stmt["currency"]:
                    if atomic:
                        raise ApiError(400, "INVALID_REQUEST",
                                       detail=f"水单 {txn_id} 缺少 entity_id/currency")
                    results.append({"bank_txn_id": txn_id, "status": "UNMATCHED",
                                    "matched_withdrawal_ids": []})
                    continue
                status, matched = self._match_statement(conn, stmt)
                # UNMATCHED 暂存时保留请求的 withdrawal_ids（乱序池等待补配）
                stored_ids = matched if status == "MATCHED" else \
                    (stmt["_requested_ids"] if status == "UNMATCHED" else [])
                self.repo.insert_bank_statement(conn, {
                    "bank_txn_id": txn_id,
                    "batch_id": batch_id,
                    "entity_id": stmt["entity_id"],
                    "currency": stmt["currency"],
                    "paid_amount": str(paid),
                    "bank_fee": str(fee),
                    "paid_at": s.get("paid_at"),
                    "status": status,
                    "matched_ids": stored_ids,
                    "recorded_at": payload.get("recorded_at") or now_iso(),
                })
                results.append({"bank_txn_id": txn_id, "status": status,
                                "matched_withdrawal_ids": matched})

            resp = {"ok": True, "batch_id": batch_id, "results": results}
            self.repo.record_event(conn, event_key, "bank_statements", resp, now_iso())
            return 200, resp

    # =====================================================================
    # #34 银行退汇冲正与退票费入账
    # =====================================================================
    def bank_return(self, payload: dict) -> tuple[int, dict]:
        return_id = payload.get("return_id")
        withdrawal_id = payload.get("withdrawal_id")
        if not return_id or not withdrawal_id:
            raise ApiError(400, "INVALID_REQUEST", detail="return_id/withdrawal_id 必填")
        try:
            fee = qd(parse_money(payload.get("return_fee", "0"), "return_fee"), 2)
            returned_at = parse_iso(payload.get("returned_at"))
            recorded_at = parse_iso(payload.get("recorded_at")) or returned_at
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))

        event_key = f"bank_return:{return_id}"
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, event_key)
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}
            w = self.repo.get_withdrawal(conn, withdrawal_id)
            if w is None:
                raise ApiError(404, "NOT_FOUND", detail=f"未知提现单: {withdrawal_id}")

            stage_fault = get_fault_stage()
            if stage_fault:
                check_stage_fault(stage_fault)

            amount = parse_money(w["amount"])
            currency = w["currency"]
            entity_id = w["entity_id"]
            if w["status"] == "PENDING":
                self.repo._bump_account_field(conn, entity_id, currency,
                                              "pending_withdrawal", str(amount), -1)
            elif w["status"] == "RECONCILED":
                self.repo._bump_account_field(conn, entity_id, currency,
                                              "withdrawn_total", str(amount), -1)
            # 本金退回已结算资金池（settled，非担保池）
            self.repo._bump_account_field(conn, entity_id, currency,
                                          "settled_balance", str(amount), +1)
            # 退汇手续费：按原结算币种扣（settled 优先，穿仓入 debt），并写总账分录
            natural_period = period_of(returned_at) if returned_at else now_iso()[:7]
            routed = self._route_period(conn, payload.get("country"), natural_period,
                                        iso_z3(returned_at), iso_z3(recorded_at))
            if fee != 0:
                self.repo.insert_ledger_entry(conn, {
                    "order_id": None,
                    "entry_type": "BANK_RETURN_FEE",
                    "period": routed,
                    "currency": currency,
                    "country": payload.get("country"),
                    "merchant_id": entity_id,
                    "agent_id": None,
                    "rider_id": None,
                    "merchant_delta": str(-fee),
                    "platform_delta": "0",
                    "agent_delta": "0",
                    "rider_delta": "0",
                    "tax_delta": "0",
                    "customer_cash_delta": str(-fee),
                    "occurred_at": iso_z3(returned_at),
                    "recorded_at": iso_z3(recorded_at),
                    "explanation": f"Bank return fee for {withdrawal_id} ({payload.get('reason', '')})",
                })
                self.repo.debit_entity_balance(conn, entity_id, currency, str(fee))

            self.repo.update_withdrawal(conn, withdrawal_id, {"status": "RETURNED"})
            self.repo.insert_bank_return(conn, {
                "return_id": return_id,
                "withdrawal_id": withdrawal_id,
                "return_fee": str(fee),
                "reason": payload.get("reason"),
                "returned_at": iso_z3(returned_at),
                "recorded_at": iso_z3(recorded_at),
            })
            resp = {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id,
                    "status": "RETURNED", "return_fee": str(fee), "duplicate": False}
            self.repo.record_event(conn, event_key, "bank_return", resp, now_iso())
            return 200, resp

    # =====================================================================
    # #35 会计期间守恒校验与封账
    # =====================================================================
    def close_period(self, payload: dict) -> tuple[int, dict]:
        country = payload.get("country")
        period = payload.get("period")
        if not country or not period:
            raise ApiError(400, "INVALID_REQUEST", detail="country/period 必填")
        closed_at = payload.get("closed_at") or now_iso()
        with self.db.transaction() as conn:
            prev = self.repo.get_closed_period(conn, country, period)
            if prev is not None:
                return 200, {"ok": True, "country": country, "period": period, "closed": True,
                             "entry_count": int(prev["entry_count"]), "duplicate": True}
            entries = conn.execute(
                "SELECT * FROM ledger_entries WHERE country=? AND period=?",
                (country, period)).fetchall()
            for e in entries:
                five = sum(Decimal(e[k]) for k in ("merchant_delta", "platform_delta",
                                                   "agent_delta", "rider_delta", "tax_delta"))
                if five != Decimal(e["customer_cash_delta"]):
                    raise ApiError(409, "PERIOD_NOT_CONSISTENT",
                                   detail=f"分录 LE_{int(e['entry_seq']):04d} 五方不守恒，拒绝关账")
            stage_fault = get_fault_stage()
            if stage_fault:
                check_stage_fault(stage_fault)
            self.repo.close_period(conn, country, period, closed_at, len(entries))
        return 200, {"ok": True, "country": country, "period": period, "closed": True,
                     "entry_count": len(entries), "duplicate": False}

    # =====================================================================
    # #36 查询国家各会计期间状态
    # =====================================================================
    def periods_status(self, query: dict[str, str]) -> tuple[int, dict]:
        country = query.get("country")
        if not country:
            raise ApiError(400, "INVALID_REQUEST", detail="缺少 country 参数")
        with self.db.transaction(immediate=False) as conn:
            counts = self.repo.period_entry_counts(conn, country)
            closed = {r["period"]: r for r in self.repo.closed_periods_list(conn, country)}
        periods = sorted(set(counts) | set(closed))
        out = []
        as_of = parse_iso(query.get("as_of"))
        as_iso = iso_z3(as_of) if as_of else None
        for p in periods:
            c = closed.get(p)
            closed_at = c["closed_at"] if c is not None else None
            if as_iso and closed_at and closed_at > as_iso:
                closed_at = None
                c = None
            out.append({"period": p, "closed": c is not None, "closed_at": closed_at,
                        "entry_count": counts.get(p, 0)})
        return 200, {"ok": True, "country": country, "periods": out}

    # =====================================================================
    # #37 年度返点与累进佣金跨期追溯重算
    # =====================================================================
    def rebates_recalculate(self, payload: dict) -> tuple[int, dict]:
        recalc_id = payload.get("recalc_id")
        country = payload.get("country")
        year = payload.get("year")
        if not recalc_id or not country or year is None:
            raise ApiError(400, "INVALID_REQUEST", detail="recalc_id/country/year 必填")
        try:
            recalculated_at = parse_iso(payload.get("recalculated_at"))
            recorded_at = parse_iso(payload.get("recorded_at")) or recalculated_at
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        rec_iso = iso_z3(recalculated_at) if recalculated_at else now_iso()
        resolved_period = None

        event_key = f"rebate:{recalc_id}"
        with self.db.transaction() as conn:
            prev = self.repo.get_rebate_recalc(conn, recalc_id)
            if prev is not None:
                return 200, {"ok": True, "recalc_id": recalc_id,
                             "resolved_period": prev["resolved_period"],
                             "adjustments": json_loads(prev["adjustments_json"]), "duplicate": True}

            stage_fault = get_fault_stage()
            if stage_fault:
                check_stage_fault(stage_fault)

            resolved_period = self._first_open_period(conn, country, rec_iso[:7])
            rule_row = self.repo.active_rule(conn, country, rec_iso)
            if rule_row is None:
                raise ApiError(404, "RULE_NOT_FOUND", detail=f"{country} 无生效规则")
            rule = self.repo.rule_from_row(rule_row)
            d = rule["currency_decimals"]
            currency = rule["settlement_currency"]
            year_prefix = f"{int(year):04d}-"

            # 该国该年订单按归属模式聚合（ASSUME 承债 → 全年订单并入承债新商家）
            orders = conn.execute(
                "SELECT * FROM orders WHERE country=? AND period LIKE ? AND status IN"
                " ('COMPLETED','CANCELLED') ORDER BY completed_at, order_id",
                (country, f"{year_prefix}%")).fetchall()
            owned: dict[str, list] = {}
            for o in orders:
                merchant_key = o["merchant_id"]
                if o["store_id"]:
                    t = self.repo.assume_transfer_at(conn, o["store_id"], rec_iso)
                    if t is not None:
                        merchant_key = t["new_merchant_id"]
                owned.setdefault(merchant_key, []).append(o)

            adjustments = []
            for merchant_id, m_orders in sorted(owned.items()):
                # 各月有效 GMV（重算口径）与全年累计
                monthly_gmv: dict[str, Decimal] = {}
                annual_gmv = Decimal("0")
                for o in m_orders:
                    if o["status"] != "COMPLETED":
                        continue
                    eff = parse_money(o["effective_gmv"] or o["goods_net"] or "0")
                    # 退款净额冲回按订单归属期
                    monthly_gmv[o["period"]] = monthly_gmv.get(o["period"], Decimal("0")) + eff
                    annual_gmv += eff
                refunds = conn.execute(
                    "SELECT r.items_amount, r.tax_amount, r.reason, o.rule_id_used, o.period"
                    " FROM refunds r JOIN orders o ON o.order_id=r.order_id"
                    " WHERE o.country=? AND o.period LIKE ?",
                    (country, f"{year_prefix}%")).fetchall()
                for r in refunds:
                    items = parse_money(r["items_amount"])
                    tax = parse_money(r["tax_amount"])
                    net_ref = (items - tax) if _tax_mode_of(conn, r["rule_id_used"]) == "INCLUSIVE" \
                        else items
                    monthly_gmv[r["period"]] = monthly_gmv.get(r["period"], Decimal("0")) - net_ref
                    annual_gmv -= net_ref

                if annual_gmv == 0:
                    continue
                tiers, _delay = self._resolve_commission(conn, rule, None, merchant_id, rec_iso)
                # 各月佣金差额（prior 按重算口径滚动累计）
                delta_pc_total = Decimal("0")
                delta_ac_total = Decimal("0")
                running = Decimal("0")
                for p in sorted(monthly_gmv):
                    gmv = monthly_gmv[p]
                    exp_pc, exp_ac = marginal_commission(tiers, running, max(Decimal("0"), gmv))
                    exp_pc = qd(exp_pc, d)
                    exp_ac = qd(exp_ac, d)
                    act_pc, act_ac = self.repo.commission_sums(conn, merchant_id, p)
                    delta_pc_total += qd(exp_pc - act_pc, d)
                    delta_ac_total += qd(exp_ac - act_ac, d)
                    running += max(Decimal("0"), gmv)
                # 全年达标返点（取满足门槛的最高一档）
                rebate_target = Decimal("0")
                best = None
                for t in rule.get("annual_rebate_tiers") or []:
                    lo = parse_money(t.get("min_annual_gmv", "0"))
                    if annual_gmv >= lo and (best is None or lo > best[0]):
                        best = (lo, parse_money(t.get("rebate_rate", "0")))
                if best is not None:
                    rebate_target = qd(annual_gmv * best[1], d)
                rebate_actual_rows = conn.execute(
                    "SELECT tax_delta FROM ledger_entries WHERE entry_type='REBATE'"
                    " AND merchant_id=? AND currency=?",
                    (merchant_id, currency)).fetchall()
                # REBATE 分录的返点记在 merchant_delta，聚合之
                rebate_rows = conn.execute(
                    "SELECT merchant_delta FROM ledger_entries WHERE entry_type='REBATE'"
                    " AND merchant_id=? AND currency=?",
                    (merchant_id, currency)).fetchall()
                rebate_actual = sum((parse_money(r["merchant_delta"] or "0")
                                     for r in rebate_rows), Decimal("0"))
                delta_rebate = qd(rebate_target - rebate_actual, d)
                _ = rebate_actual_rows

                delta_merchant = qd(-(delta_pc_total + delta_ac_total) + delta_rebate, d)
                if delta_pc_total == 0 and delta_ac_total == 0 and delta_rebate == 0:
                    continue

                # 佣金差额：ADJUSTMENT 分录（三方差额和恒为 0）
                if delta_pc_total != 0 or delta_ac_total != 0:
                    adj_merchant = qd(-(delta_pc_total + delta_ac_total), d)
                    self.repo.insert_ledger_entry(conn, {
                        "order_id": None,
                        "entry_type": "ADJUSTMENT",
                        "period": resolved_period,
                        "currency": currency,
                        "country": country,
                        "merchant_id": merchant_id,
                        "agent_id": None,
                        "rider_id": None,
                        "merchant_delta": str(adj_merchant),
                        "platform_delta": str(delta_pc_total),
                        "agent_delta": str(delta_ac_total),
                        "rider_delta": "0",
                        "tax_delta": "0",
                        "customer_cash_delta": "0",
                        "occurred_at": rec_iso,
                        "recorded_at": iso_z3(recorded_at),
                        "explanation": f"Annual bracket recalculation ({recalc_id})",
                    })
                # REBATE 返点部分单写 REBATE 分录（platform ↔ merchant，五方和 0）
                if delta_rebate != 0:
                    self.repo.insert_ledger_entry(conn, {
                        "order_id": None,
                        "entry_type": "REBATE",
                        "period": resolved_period,
                        "currency": currency,
                        "country": country,
                        "merchant_id": merchant_id,
                        "agent_id": None,
                        "rider_id": None,
                        "merchant_delta": str(delta_rebate),
                        "platform_delta": str(-delta_rebate),
                        "agent_delta": "0",
                        "rider_delta": "0",
                        "tax_delta": "0",
                        "customer_cash_delta": "0",
                        "occurred_at": rec_iso,
                        "recorded_at": iso_z3(recorded_at),
                        "explanation": f"Annual rebate ({recalc_id})",
                    })
                # 佣金记录按自然月回写（下次重算幂等收敛）
                running2 = Decimal("0")
                for p in sorted(monthly_gmv):
                    gmv = monthly_gmv[p]
                    exp_pc, exp_ac = marginal_commission(tiers, running2, max(Decimal("0"), gmv))
                    act_pc, act_ac = self.repo.commission_sums(conn, merchant_id, p)
                    dpc = qd(qd(exp_pc, d) - act_pc, d)
                    dac = qd(qd(exp_ac, d) - act_ac, d)
                    if dpc != 0 or dac != 0:
                        self.repo.insert_commission_record(conn, {
                            "order_id": None, "merchant_id": merchant_id, "period": p,
                            "currency": currency,
                            "platform_commission": str(dpc), "agent_commission": str(dac),
                            "kind": "BRACKET_ADJ", "occurred_at": rec_iso,
                            "recorded_at": iso_z3(recorded_at),
                        })
                    running2 += max(Decimal("0"), gmv)

                if delta_merchant > 0:
                    self.repo.credit_pending(conn, merchant_id, currency, str(delta_merchant))
                elif delta_merchant < 0:
                    self.repo.debit_merchant_with_pool(conn, merchant_id, currency, str(-delta_merchant))
                # platform 净承担：佣金差额 − 返点（返点由平台返还商家）
                platform_net = qd(delta_pc_total - delta_rebate, d)
                if platform_net > 0:
                    self.repo.credit_pending(conn, PLATFORM_ENTITY, currency, str(platform_net))
                elif platform_net < 0:
                    self.repo.debit_entity_balance(conn, PLATFORM_ENTITY, currency, str(-platform_net))
                if delta_ac_total != 0:
                    agent_id = self._merchant_agent(conn, merchant_id)
                    if agent_id:
                        if delta_ac_total > 0:
                            self.repo.credit_pending(conn, agent_id, currency, str(delta_ac_total))
                        else:
                            self.repo.debit_entity_balance(conn, agent_id, currency,
                                                           str(-delta_ac_total))

                adjustments.append({
                    "merchant_id": merchant_id,
                    "currency": currency,
                    "delta_merchant_net": str(delta_merchant),
                    "delta_platform_net": str(qd(delta_pc_total - delta_rebate, d)),
                    "delta_agent_net": str(delta_ac_total),
                })

            self.repo.insert_rebate_recalc(conn, {
                "recalc_id": recalc_id, "country": country, "year": int(year),
                "resolved_period": resolved_period, "adjustments": adjustments,
                "recalculated_at": rec_iso, "recorded_at": iso_z3(recorded_at),
            })
            return 200, {"ok": True, "recalc_id": recalc_id, "resolved_period": resolved_period,
                         "adjustments": adjustments, "duplicate": False}

    # =====================================================================
    # #38 总部全量双时间线审计快照导出
    # =====================================================================
    def audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        actor = self._actor()
        if actor != "HQ":
            raise ApiError(403, "FORBIDDEN")
        as_of = parse_iso(query.get("as_of"))
        as_iso = iso_z3(as_of) if as_of else None
        with self.db.transaction(immediate=False) as conn:
            def within(ts: str | None) -> bool:
                return as_iso is None or not ts or ts <= as_iso

            orders = [o for o in conn.execute(
                "SELECT * FROM orders ORDER BY rowid").fetchall() if within(o["recorded_at"])]
            entries = [e for e in conn.execute(
                "SELECT * FROM ledger_entries ORDER BY entry_seq").fetchall() if within(e["recorded_at"])]
            accounts = conn.execute("SELECT * FROM accounts ORDER BY entity_id, currency").fetchall()
            campaigns = [c for c in conn.execute(
                "SELECT * FROM campaigns ORDER BY campaign_id").fetchall() if within(c["recorded_at"])]
            closed_periods = [c for c in conn.execute(
                "SELECT * FROM closed_periods ORDER BY country, period").fetchall()
                if within(c["closed_at"])]
            withdrawals = [w for w in conn.execute(
                "SELECT * FROM withdrawals ORDER BY rowid").fetchall() if within(w["recorded_at"])]
            statements = [s for s in conn.execute(
                "SELECT * FROM bank_statements ORDER BY rowid").fetchall() if within(s["recorded_at"])]
            pending_ooo = self.repo.pending_unprocessed_events(conn)

        out_orders = [{
            "order_id": o["order_id"], "country": o["country"], "store_id": o["store_id"],
            "status": o["status"], "funds_stage": o["funds_stage"],
            "settlement_currency": o["settle_currency"], "merchant_id": o["merchant_id"],
            "agent_id": o["agent_id"], "rider_id": o["rider_id"],
        } for o in orders]
        out_entries = [{
            "entry_id": f"LE_{int(e['entry_seq']):04d}",
            "order_id": e["order_id"], "entry_type": e["entry_type"], "country": e["country"],
            "period": e["period"], "currency": e["currency"], "merchant_id": e["merchant_id"],
            "agent_id": e["agent_id"], "rider_id": e["rider_id"],
            "merchant_delta": e["merchant_delta"], "platform_delta": e["platform_delta"],
            "agent_delta": e["agent_delta"], "rider_delta": e["rider_delta"],
            "tax_delta": e["tax_delta"], "customer_cash_delta": e["customer_cash_delta"],
            "occurred_at": e["occurred_at"], "recorded_at": e["recorded_at"],
        } for e in entries]
        out_accounts = []
        for a in accounts:
            settled = parse_money(a["settled_balance"] or "0")
            frozen = parse_money(a["frozen_balance"] or "0")
            pw = parse_money(a["pending_withdrawal"] or "0")
            debt = parse_money(a["debt_balance"] or "0")
            out_accounts.append({
                "entity_id": a["entity_id"], "currency": a["currency"],
                "pending_balance": a["pending_balance"], "settled_balance": a["settled_balance"],
                "frozen_balance": a["frozen_balance"], "debt_balance": a["debt_balance"],
                "withdrawn_total": a["withdrawn_total"], "pending_withdrawal": a["pending_withdrawal"],
                "available_balance": str(max(Decimal("0"), settled - frozen - debt)),
            })
        out_campaigns = [{
            "campaign_id": c["campaign_id"], "currency": c["currency"],
            "budget_cap": c["budget_cap"], "budget_used": c["budget_used"],
            "budget_remaining": q(parse_money(c["budget_cap"]) - parse_money(c["budget_used"] or "0"), 2),
        } for c in campaigns]
        out_closed = [{"country": c["country"], "period": c["period"], "closed_at": c["closed_at"]}
                      for c in closed_periods]
        out_wd = [{
            "withdrawal_id": w["withdrawal_id"], "entity_id": w["entity_id"],
            "amount": w["amount"], "currency": w["currency"],
            "payout_currency": w["payout_currency"], "payout_amount": w["payout_amount"],
            "status": w["status"],
        } for w in withdrawals]
        out_bs = [{
            "bank_txn_id": s["bank_txn_id"], "entity_id": s["entity_id"], "currency": s["currency"],
            "paid_amount": s["paid_amount"], "bank_fee": s["bank_fee"], "status": s["status"],
        } for s in statements]
        out_ooo = [{
            "order_id": p["order_id"], "action": p["action"], "event_id": p["event_id"],
            "recorded_at": p["recorded_at"],
        } for p in pending_ooo]
        return 200, {
            "ok": True, "as_of": query.get("as_of"),
            "orders": out_orders, "ledger_entries": out_entries, "accounts": out_accounts,
            "campaigns": out_campaigns, "closed_periods": out_closed,
            "withdrawals": out_wd, "bank_statements": out_bs, "pending_out_of_order": out_ooo,
        }


# ---------------------------------------------------------------------------
# 模块级辅助
# ---------------------------------------------------------------------------
def iso_z3(dt) -> str | None:
    from money import iso_z
    return iso_z(dt) if dt is not None else None


def iso_date_of(dt) -> str | None:
    return iso_z3(dt)[:10] if dt is not None else None


def _payout_decimals(currency: str) -> int:
    if currency in ("JPY", "KRW", "VND", "CLP", "ISK"):
        return 0
    return 2


def _tax_mode_of(conn, rule_id: str | None) -> str:
    if not rule_id:
        return "INCLUSIVE"
    row = conn.execute("SELECT tax_mode FROM rules WHERE rule_id=?", (rule_id,)).fetchone()
    return row["tax_mode"] if row is not None else "INCLUSIVE"


def _subset_sum(amounts: list[Decimal], target: Decimal) -> list[int] | None:
    """确定性子集和搜索（按输入顺序 DFS；提现单数量受限，直接回溯即可）。"""
    n = len(amounts)
    if n > 24:
        amounts = amounts[:24]
        n = 24
    path: list[int] = []

    def dfs(i: int, remaining: Decimal) -> list[int] | None:
        if remaining == 0:
            return list(path)
        if i >= n or remaining < 0:
            return None
        path.append(i)
        got = dfs(i + 1, remaining - amounts[i])
        if got is not None:
            return got
        path.pop()
        return dfs(i + 1, remaining)

    return dfs(0, target)
