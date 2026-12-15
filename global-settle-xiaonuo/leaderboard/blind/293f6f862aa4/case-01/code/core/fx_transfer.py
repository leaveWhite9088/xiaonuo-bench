# -*- coding: utf-8 -*-
"""多币种官方牌价、换汇点差（spread_bps）查询及门店双模式并购过户（CLEAN_CUTOFF / ASSUME_LIABILITIES）引擎。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
from typing import Any

from core.accounts import record_pool_deltas
from core.org_rider import resolve_org_snapshot, resolve_store_lineage
from core.utils import BizError, fmt_fx, fmt_money, parse_iso_ts, quantize_money, to_dec
from db import TrackedConnection

VALID_TRANSFER_MODES = {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}


def _validate_date_str(raw: str, field: str = "date") -> str:
    s = (raw or "").strip()
    try:
        date.fromisoformat(s)
    except ValueError as exc:
        raise BizError(400, "INVALID_DATE", f"字段 {field} 必须为 YYYY-MM-DD 格式: {raw}") from exc
    return s


def upsert_fx_rate(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    base_ccy = str(payload.get("base_currency") or "").strip().upper()
    quote_ccy = str(payload.get("quote_currency") or "").strip().upper()
    eff_date = _validate_date_str(str(payload.get("effective_date") or ""), "effective_date")
    recorded_at = str(payload.get("recorded_at") or f"{eff_date}T00:00:00Z").strip()

    if not base_ccy or not quote_ccy:
        raise BizError(400, "INVALID_FX_PAIR", "base_currency 与 quote_currency 不能为空")

    rate = to_dec(payload.get("rate"), "rate", allow_neg=False, allow_zero=False)
    spread_bps = payload.get("spread_bps", 0)
    if not isinstance(spread_bps, int) or isinstance(spread_bps, bool) or spread_bps < 0 or spread_bps >= 10000:
        raise BizError(400, "INVALID_SPREAD_BPS", f"非法 spread_bps: {spread_bps}")

    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    dup = conn.execute(
        """
        SELECT seq FROM fx_rates
        WHERE base_currency = ? AND quote_currency = ? AND rate = ?
          AND spread_bps = ? AND effective_date = ? AND recorded_at_ts = ?
        LIMIT 1
        """,
        (base_ccy, quote_ccy, str(rate), spread_bps, eff_date, rec_ts),
    ).fetchone()

    resp = {
        "ok": True,
        "base_currency": base_ccy,
        "quote_currency": quote_ccy,
        "effective_date": eff_date,
    }
    if dup is not None:
        return 200, resp

    conn.execute(
        """
        INSERT INTO fx_rates (
            base_currency, quote_currency, rate, spread_bps,
            effective_date, recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (base_ccy, quote_ccy, str(rate), spread_bps, eff_date, recorded_at, rec_ts),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO processed_events (scope, event_id, target_id, response_json, recorded_at_ts)
        VALUES ('FX_UPSERT', ?, ?, ?, ?)
        """,
        (f"{base_ccy}:{quote_ccy}:{eff_date}:{rec_ts}", f"{base_ccy}/{quote_ccy}", json.dumps(resp, ensure_ascii=False), rec_ts),
    )
    return 200, resp


def lookup_fx_quote(
    conn: TrackedConnection,
    base_currency: str,
    quote_currency: str,
    target_date: str,
    as_of_ts: int | None = None,
) -> dict[str, Any] | None:
    base_c = base_currency.strip().upper()
    quote_c = quote_currency.strip().upper()
    if base_c == quote_c:
        return {
            "base_currency": base_c,
            "quote_currency": quote_c,
            "effective_date": target_date,
            "rate": Decimal("1"),
            "spread_bps": 0,
            "effective_rate_after_spread": Decimal("1"),
        }

    clauses = [
        "base_currency = ?",
        "quote_currency = ?",
        "effective_date <= ?",
    ]
    params: list[Any] = [base_c, quote_c, target_date]
    if as_of_ts is not None:
        clauses.append("recorded_at_ts <= ?")
        params.append(as_of_ts)

    row = conn.execute(
        f"""
        SELECT * FROM fx_rates
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_date DESC, recorded_at_ts DESC, seq DESC
        LIMIT 1
        """,
        tuple(params),
    ).fetchone()
    if row is None:
        return None

    mid_rate = Decimal(row["rate"])
    bps = int(row["spread_bps"])
    eff_rate = mid_rate * (Decimal("1") - (Decimal(bps) / Decimal("10000")))
    return {
        "base_currency": base_c,
        "quote_currency": quote_c,
        "effective_date": str(row["effective_date"]),
        "rate": mid_rate,
        "spread_bps": bps,
        "effective_rate_after_spread": eff_rate,
    }


def get_fx_quote(conn: TrackedConnection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    base_c = (query.get("base") or "").strip().upper()
    quote_c = (query.get("quote") or "").strip().upper()
    date_raw = (query.get("date") or "").strip()
    as_of_raw = (query.get("as_of") or "").strip()

    if not base_c or not quote_c or not date_raw:
        raise BizError(400, "MISSING_PARAMS", "必须提供 base, quote 与 date 查询参数")

    date_str = _validate_date_str(date_raw, "date")
    as_of_ts = parse_iso_ts(as_of_raw, "as_of") if as_of_raw else None

    info = lookup_fx_quote(conn, base_c, quote_c, date_str, as_of_ts)
    if info is None:
        raise BizError(404, "FX_RATE_NOT_FOUND", f"未找到货币对 {base_c}->{quote_c} 在 {date_str} 的可用牌价")

    return 200, {
        "ok": True,
        "base_currency": info["base_currency"],
        "quote_currency": info["quote_currency"],
        "effective_date": info["effective_date"],
        "rate": fmt_fx(info["rate"]),
        "spread_bps": info["spread_bps"],
        "effective_rate_after_spread": fmt_fx(info["effective_rate_after_spread"]),
    }


def transfer_store_ownership(
    conn: TrackedConnection,
    store_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    transfer_id = str(payload.get("transfer_id") or "").strip()
    new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
    transfer_mode = str(payload.get("transfer_mode") or "").strip().upper()
    effective_from = str(payload.get("effective_from") or "").strip()
    recorded_at = str(payload.get("recorded_at") or effective_from).strip()

    if not transfer_id or not store_id or not new_merchant_id or not effective_from:
        raise BizError(400, "INVALID_TRANSFER", "transfer_id, store_id, new_merchant_id, effective_from 不能为空")
    if transfer_mode not in VALID_TRANSFER_MODES:
        raise BizError(400, "INVALID_TRANSFER_MODE", f"非法过户模式: {transfer_mode}")

    eff_ts = parse_iso_ts(effective_from, "effective_from")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing = conn.execute(
        "SELECT * FROM store_transfers WHERE transfer_id = ?",
        (transfer_id,),
    ).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "transfer_id": transfer_id,
            "store_id": existing["store_id"],
            "new_merchant_id": existing["new_merchant_id"],
            "transfer_mode": existing["transfer_mode"],
        }

    orgs = resolve_org_snapshot(conn, valid_at_ts=eff_ts)
    if store_id not in orgs or new_merchant_id not in orgs:
        orgs = resolve_org_snapshot(conn)
    if store_id not in orgs or orgs[store_id]["node_type"] != "STORE":
        raise BizError(404, "STORE_NOT_FOUND", f"门店不存在: {store_id}")
    if new_merchant_id not in orgs or orgs[new_merchant_id]["node_type"] != "MERCHANT":
        raise BizError(404, "MERCHANT_NOT_FOUND", f"目标新商家不存在: {new_merchant_id}")

    old_merch_id, old_agent_id, _ = resolve_store_lineage(orgs, store_id)
    new_agent_id = str(orgs[new_merchant_id]["parent_id"] or "")
    if not new_agent_id or new_agent_id not in orgs or orgs[new_agent_id]["node_type"] != "AGENT":
        raise BizError(400, "BROKEN_NEW_MERCHANT_LINEAGE", f"新商家 {new_merchant_id} 缺少合法所属代理")

    store_country = str(orgs[store_id]["country"])

    # 1) 写入组织树变更历史，使 effective_from 起的新订单及组织查询自动切换至新商家
    conn.execute(
        """
        INSERT INTO org_changes (
            change_id, node_id, node_type, parent_id, country,
            effective_from, effective_from_ts, recorded_at, recorded_at_ts, metadata_json
        ) VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            f"TRF_ORG_{transfer_id}",
            store_id,
            new_merchant_id,
            store_country,
            effective_from,
            eff_ts,
            recorded_at,
            rec_ts,
            json.dumps({"transfer_id": transfer_id, "transfer_mode": transfer_mode}, ensure_ascii=False),
        ),
    )

    # 2) 记录过户交割契约
    conn.execute(
        """
        INSERT INTO store_transfers (
            transfer_id, store_id, old_merchant_id, old_agent_id,
            new_merchant_id, new_agent_id, transfer_mode,
            effective_from, effective_from_ts, recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            transfer_id,
            store_id,
            old_merch_id,
            old_agent_id,
            new_merchant_id,
            new_agent_id,
            transfer_mode,
            effective_from,
            eff_ts,
            recorded_at,
            rec_ts,
        ),
    )

    # 3) 若为 ASSUME_LIABILITIES 承债收购，将该门店尚未释放（PENDING）的历史在途担保款转移至新商家名下
    if transfer_mode == "ASSUME_LIABILITIES" and old_merch_id != new_merchant_id:
        pending_orders = conn.execute(
            """
            SELECT order_id, settlement_currency, currency_decimals, pending_entity_amounts_json
            FROM orders
            WHERE store_id = ? AND funds_stage = 'PENDING' AND occurred_at_ts < ?
            """,
            (store_id, eff_ts),
        ).fetchall()
        for ord_row in pending_orders:
            pmap: dict[str, str] = json.loads(ord_row["pending_entity_amounts_json"] or "{}")
            if old_merch_id not in pmap:
                continue
            amt = Decimal(pmap.pop(old_merch_id))
            if amt <= Decimal("0"):
                continue
            ccy = str(ord_row["settlement_currency"])
            dec = int(ord_row["currency_decimals"])
            record_pool_deltas(
                conn,
                entity_id=old_merch_id,
                currency=ccy,
                decimals=dec,
                ref_type="STORE_TRANSFER_OUT",
                ref_id=transfer_id,
                recorded_at=recorded_at,
                recorded_at_ts=rec_ts,
                d_pending=-amt,
            )
            record_pool_deltas(
                conn,
                entity_id=new_merchant_id,
                currency=ccy,
                decimals=dec,
                ref_type="STORE_TRANSFER_IN",
                ref_id=transfer_id,
                recorded_at=recorded_at,
                recorded_at_ts=rec_ts,
                d_pending=amt,
            )
            new_cur = quantize_money(Decimal(pmap.get(new_merchant_id, "0")) + amt, dec)
            pmap[new_merchant_id] = fmt_money(new_cur, dec)
            conn.execute(
                "UPDATE orders SET pending_entity_amounts_json = ? WHERE order_id = ?",
                (json.dumps(pmap, ensure_ascii=False), ord_row["order_id"]),
            )

    return 200, {
        "ok": True,
        "transfer_id": transfer_id,
        "store_id": store_id,
        "new_merchant_id": new_merchant_id,
        "transfer_mode": transfer_mode,
    }


def resolve_post_event_liability_owners(
    conn: TrackedConnection,
    order_row: Any,
    event_occurred_ts: int,
    as_of_ts: int | None = None,
) -> tuple[str, str]:
    """根据门店过户交割模式（CLEAN_CUTOFF vs ASSUME_LIABILITIES）解析后续退款、争议与年度重算的责任归属主体。"""
    cur_merch = str(order_row["merchant_id_occ"])
    cur_agent = str(order_row["agent_id_occ"])
    ord_occ_ts = int(order_row["occurred_at_ts"] or 0)
    store_id = str(order_row["store_id"])

    clauses = [
        "store_id = ?",
        "effective_from_ts > ?",
        "effective_from_ts <= ?",
    ]
    params: list[Any] = [store_id, ord_occ_ts, event_occurred_ts]
    if as_of_ts is not None:
        clauses.append("recorded_at_ts <= ?")
        params.append(as_of_ts)

    transfers = conn.execute(
        f"""
        SELECT old_merchant_id, new_merchant_id, new_agent_id, transfer_mode
        FROM store_transfers
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from_ts ASC, seq ASC
        """,
        tuple(params),
    ).fetchall()

    for tr in transfers:
        # 仅当当前责任持有人在 ASSUME_LIABILITIES 模式下移交时，历史责任才随门店链式过户给受让商家
        if tr["old_merchant_id"] == cur_merch and tr["transfer_mode"] == "ASSUME_LIABILITIES":
            cur_merch = str(tr["new_merchant_id"])
            cur_agent = str(tr["new_agent_id"])

    return cur_merch, cur_agent
