#!/usr/bin/env python3
"""Round 3 FX, transfer, withdrawal, reconciliation, close and rebate checks."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import tempfile

from db import DatabaseManager, FaultInjectedError, request_scope
from errors import APIError
from self_test_round2 import complete, order, refund, seed


def add_merchant(service, merchant="M2", agent="AG2"):
    service.upsert_org({"change_id": "C" + agent, "node_id": agent, "node_type": "AGENT", "parent_id": "HQ", "country": "DE",
                        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
    service.upsert_org({"change_id": "C" + merchant, "node_id": merchant, "node_type": "MERCHANT", "parent_id": agent, "country": "DE",
                        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})


def release(service):
    return service.release_settlements({"release_id": "REL", "country": "DE", "release_until": "2026-01-10T00:00:00Z",
                                        "recorded_at": "2026-01-10T00:00:01Z"})[1]


def withdrawal(service, withdrawal_id, amount="50.00", at="2026-01-20T00:00:00Z"):
    return service.request_withdrawal({"withdrawal_id": withdrawal_id, "entity_id": "M", "amount": amount, "currency": "EUR",
                                       "payout_currency": "EUR", "requested_at": at, "recorded_at": at})[1]


def test_fx_lock_and_refund():
    rule = {"rule_id": "RULE", "country": "DE", "settlement_currency": "USD", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "EXCLUSIVE", "default_tax_rate": "0", "category_tax_rates": {}, "settlement_delay_days": 1,
        "commission_tiers": [{"min_gmv": "0", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}],
        "annual_rebate_tiers": [], "ext_config": {}}
    tmp, service = seed(rule)
    try:
        service.upsert_fx_rate({"base_currency": "EUR", "quote_currency": "USD", "rate": "1.2000", "spread_bps": 50,
                                "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z"})
        payload = order("FX", "EFX", "100.00", "105.00")
        payload["order_currency"] = "EUR"
        assert service.create_order(payload)[0] == 200
        settled = complete(service, "FX", "TFX")
        assert settled["splits"]["customer_paid"] == "126.00", settled
        refund(service, "FX", "RFX", "100.00", "5.00", "105.00")
        assert service.get_account_balance("M", {"currency": "USD"})[1]["pending_balance"] == "0.00"
    finally:
        tmp.cleanup()


def test_withdrawal_concurrency_and_return():
    tmp, service = seed()
    try:
        service.create_order(order("W", "EW"))
        complete(service, "W", "TW")
        release(service)
        def request(index):
            try:
                return service.request_withdrawal({"withdrawal_id": f"WD{index}", "entity_id": "M", "amount": "50.00",
                    "currency": "EUR", "payout_currency": "EUR", "requested_at": "2026-01-20T00:00:00Z",
                    "recorded_at": "2026-01-20T00:00:01Z"})[0]
            except APIError as error:
                return error.status
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(request, (1, 2)))
        assert sorted(results) == [200, 409], results
        winner = "WD1" if results[0] == 200 else "WD2"
        matched = service.import_bank_statements({"batch_id": "BAT", "recorded_at": "2026-01-21T00:00:00Z", "statements": [{
            "bank_txn_id": "BTX", "entity_id": "M", "currency": "EUR", "paid_amount": "50.00", "bank_fee": "0.00",
            "paid_at": "2026-01-21T00:00:00Z", "withdrawal_ids": [winner]}]})[1]
        assert matched["results"][0]["status"] == "MATCHED", matched
        assert service.get_account_balance("M", {"currency": "EUR"})[1]["withdrawn_total"] == "50.00"
        returned = service.bank_return({"return_id": "RET", "withdrawal_id": winner, "return_fee": "5.00",
            "returned_at": "2026-01-22T00:00:00Z", "recorded_at": "2026-01-22T00:00:01Z"})[1]
        assert returned["status"] == "RETURNED"
        balance = service.get_account_balance("M", {"currency": "EUR"})[1]
        assert balance["withdrawn_total"] == "0.00" and balance["settled_balance"] == "73.00", balance
    finally:
        tmp.cleanup()


def test_out_of_order_statement_and_atomic_rollback():
    tmp, service = seed()
    try:
        service.create_order(order("W", "EW"))
        complete(service, "W", "TW")
        release(service)
        statement = {"bank_txn_id": "BTX", "entity_id": "M", "currency": "EUR", "paid_amount": "50.00", "bank_fee": "0.00",
                     "paid_at": "2026-01-21T00:00:00Z", "withdrawal_ids": ["WD"]}
        result = service.import_bank_statements({"batch_id": "B1", "recorded_at": "2026-01-21T00:00:00Z", "statements": [statement]})[1]
        assert result["results"][0]["status"] == "UNMATCHED", result
        withdrawal(service, "WD")
        with service.db.transaction(immediate=False) as conn:
            assert conn.execute("SELECT status FROM withdrawals WHERE withdrawal_id='WD'").fetchone()[0] == "RECONCILED"
            assert conn.execute("SELECT status FROM bank_statements WHERE bank_txn_id='BTX'").fetchone()[0] == "MATCHED"
        try:
            with request_scope(fault_after_writes=1):
                service.import_bank_statements({"batch_id": "B2", "recorded_at": "2026-01-23T00:00:00Z", "statements": [{
                    "bank_txn_id": "BTX2", "entity_id": "M", "currency": "EUR", "paid_amount": "1.00", "bank_fee": "0.00",
                    "paid_at": "2026-01-23T00:00:00Z", "withdrawal_ids": []}]})
        except FaultInjectedError:
            pass
        else:
            raise AssertionError("fault injection did not fire")
        with service.db.transaction(immediate=False) as conn:
            assert conn.execute("SELECT 1 FROM reconciliation_batches WHERE batch_id='B2'").fetchone() is None
            assert conn.execute("SELECT 1 FROM bank_statements WHERE bank_txn_id='BTX2'").fetchone() is None
    finally:
        tmp.cleanup()


def test_closed_period_routing():
    tmp, service = seed()
    try:
        service.create_order(order("P", "EP"))
        service.close_period({"country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z"})
        complete(service, "P", "TP")
        entries = service.org_ledger("M", {})[1]["entries"]
        assert entries and entries[0]["period"] == "2026-02", entries
        status = service.period_status({"country": "DE"})[1]["periods"]
        assert next(item for item in status if item["period"] == "2026-01")["closed"] is True
    finally:
        tmp.cleanup()


def test_transfer_modes():
    for mode in ("CLEAN_CUTOFF", "ASSUME_LIABILITIES"):
        tmp, service = seed()
        try:
            add_merchant(service)
            service.create_order(order("OLD", "EOLD"))
            complete(service, "OLD", "TOLD")
            if mode == "CLEAN_CUTOFF":
                release(service)
            service.transfer_store("S", {"transfer_id": "TR", "new_merchant_id": "M2", "transfer_mode": mode,
                "effective_from": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:01Z"})
            if mode == "ASSUME_LIABILITIES":
                release(service)
                assert service.get_account_balance("M2", {"currency": "EUR"})[1]["settled_balance"] != "0.00"
            else:
                refund(service, "OLD", "ROLD", "107.00", "5.00", "112.00")
                assert service.get_account_balance("M", {"currency": "EUR"})[1]["settled_balance"] == "0.00"
                assert service.get_account_balance("M2", {"currency": "EUR"})[1]["settled_balance"] == "0.00"
            new_order = order("NEW", "ENEW", at="2026-02-02T00:00:00Z")
            service.create_order(new_order)
            with service.db.transaction(immediate=False) as conn:
                assert conn.execute("SELECT merchant_id FROM orders WHERE order_id='NEW'").fetchone()[0] == "M2"
        finally:
            tmp.cleanup()


def test_rebate_idempotency_and_audit_auth():
    tmp, service = seed()
    try:
        service.publish_rule({"rule_id": "RULE2", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
            "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-02T00:00:00Z",
            "tax_mode": "INCLUSIVE", "default_tax_rate": "0.07", "category_tax_rates": {}, "settlement_delay_days": 1,
            "commission_tiers": [{"min_gmv": "0", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}],
            "annual_rebate_tiers": [{"min_annual_gmv": "50.00", "rebate_rate": "0.02"}], "ext_config": {}})
        service.create_order(order("R", "ER"))
        complete(service, "R", "TR")
        result = service.recalculate_rebates({"recalc_id": "REB", "country": "DE", "year": 2026,
                                              "recalculated_at": "2027-01-05T00:00:00Z"})[1]
        assert result["resolved_period"] == "2027-01", result
        assert result["adjustments"], result
        count = service.org_ledger("M", {})[1]["entry_count"]
        duplicate = service.recalculate_rebates({"recalc_id": "REB", "country": "DE", "year": 2026,
                                                 "recalculated_at": "2027-01-05T00:00:00Z"})[1]
        assert duplicate["duplicate"] is True and service.org_ledger("M", {})[1]["entry_count"] == count
        try:
            with request_scope(actor_id="M"):
                service.audit_snapshot({})
        except APIError as error:
            assert error.status == 403
        else:
            raise AssertionError("audit snapshot allowed non-HQ")
    finally:
        tmp.cleanup()


if __name__ == "__main__":
    test_fx_lock_and_refund()
    test_withdrawal_concurrency_and_return()
    test_out_of_order_statement_and_atomic_rollback()
    test_closed_period_routing()
    test_transfer_modes()
    test_rebate_idempotency_and_audit_auth()
    print("[PASS] Round 3 FX/transfer/withdrawal/reconciliation/close/rebate checks")
