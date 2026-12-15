# -*- coding: utf-8 -*-
"""会计期间服务：关账校验与封存、期间状态查询，以及所有总账分录入账前的“未关账期间”路由。

关账纪律（TASK_ROUND3 §一.4）：
- 关账前校验该国该期间全部总账分录严格五方守恒，并核对受影响实体的账户净头寸与分录合计，不通过则 409；
- 已关账期间永久封存，任何业务事件都不得再把分录记入；
- 任何分录入账前都经 route() 路由：从 max(自然归属月, 系统记录月) 起，取该国第一个未关账的会计月。

“系统记录月”取事件自己的系统知晓时间（recorded_at）所在的月份——本基准的业务时钟由请求给出，
评测的模拟时钟可以超前于真实时钟，用墙上时钟会让落账结果取决于运行日期。
"""
from __future__ import annotations

from decimal import Decimal

from core import timeutil as tu
from core import validate as v
from core.errors import ApiError, bad_request
from db import fault_checkpoint
from domain.parties import PARTIES
from services.transfers import owners_after_takeover

_MAX_LOOKAHEAD_MONTHS = 1200          # 100 年：即便全部期间都关账也不会无限顺延


def next_period(period: str) -> str:
    year, month = int(period[:4]), int(period[5:7])
    if month == 12:
        return f"{year + 1:04d}-01"
    return f"{year:04d}-{month + 1:02d}"


def is_period(period: str) -> bool:
    return len(period) == 7 and period[4] == "-" and period[:4].isdigit() and period[5:].isdigit() \
        and 1 <= int(period[5:]) <= 12


class PeriodService:
    # -------------------- 路由 --------------------
    def closed_periods(self, conn, country: str) -> set[str]:
        if not country:
            return set()
        return {row[0] for row in conn.execute("SELECT period FROM closed_periods WHERE country=?", (country,))}

    def is_closed(self, conn, country: str, period: str) -> bool:
        if not country:
            return False
        return conn.execute(
            "SELECT 1 FROM closed_periods WHERE country=? AND period=?", (country, period)
        ).fetchone() is not None

    def route(self, conn, country: str, natural_period: str, recorded_at) -> str:
        """自然归属月 -> 实际落账月：从 max(自然归属月, 系统记录月) 起该国第一个未关账的会计月。"""
        if not country or not is_period(natural_period):
            return natural_period
        period = max(natural_period, tu.period(recorded_at))
        closed = self.closed_periods(conn, country)
        for _ in range(_MAX_LOOKAHEAD_MONTHS):
            if period not in closed:
                return period
            period = next_period(period)
        return period

    # -------------------- #35 会计期间守恒校验与封账 --------------------
    def close(self, conn, payload: dict) -> dict:
        country = v.optional_code(payload, "country")
        period = v.require_str(payload, "period", max_len=7)
        closed_at = v.require_time(payload, "closed_at")
        recorded_at = v.optional_time(payload, "recorded_at") or closed_at
        if not is_period(period):
            raise bad_request("INVALID_REQUEST", "period 必须是 YYYY-MM")
        body = {"ok": True, "country": country, "period": period, "closed": True}
        existing = conn.execute(
            "SELECT entry_count FROM closed_periods WHERE country=? AND period=?", (country, period)
        ).fetchone()
        if existing is not None:                                   # 已关账：幂等返回，不重复封存
            return {**body, "entry_count": existing["entry_count"], "duplicate": True}

        failures = self.check_conservative(conn, country, period)
        if failures:
            raise ApiError(409, "LEDGER_NOT_CONSERVED", "；".join(failures[:5]))
        entry_count = conn.execute(
            "SELECT COUNT(*) FROM ledger_entries WHERE country=? AND period=?", (country, period)
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO closed_periods(country, period, closed_at, recorded_at, entry_count) VALUES (?,?,?,?,?)",
            (country, period, tu.key(closed_at), tu.key(recorded_at), entry_count),
        )
        fault_checkpoint("PERIOD_CLOSED")
        return {**body, "entry_count": entry_count, "duplicate": False}

    def check_conservative(self, conn, country: str, period: str) -> list[str]:
        """该国该期间能否关账：逐条分录五方守恒 + 受影响实体“分录合计 == 账户净头寸”。空列表 = 通过。

        受影响实体按承接后的归属认定（承债过户搬了资金池、没有改写分录）；分录合计跨全部期间——账户是累计值。
        """
        failures: list[str] = []
        rows = conn.execute(
            "SELECT seq, entry_id, merchant_id, agent_id, rider_id, currency, merchant_delta, platform_delta, agent_delta,"
            " rider_delta, tax_delta, customer_cash_delta FROM ledger_entries WHERE country=? AND period=? ORDER BY seq",
            (country, period),
        ).fetchall()
        for row in rows:
            amounts = [Decimal(row[f"{party}_delta"]) for party in PARTIES]
            if sum(amounts, Decimal(0)) != Decimal(row["customer_cash_delta"]):
                failures.append(f"分录 {row['entry_id']} 五方变动之和 ≠ 顾客实付现金变动")

        takeovers = {row["entry_seq"]: row for row in conn.execute(
            "SELECT entry_seq, to_merchant_id, to_agent_id FROM entry_takeovers"
        )}

        def attributed(row) -> list[tuple[str | None, str, Decimal]]:
            """一行分录承接后记在谁名下的 (主体, 币种, 变动额)；骑手份额不参与承接。"""
            merchant_id, agent_id = owners_after_takeover(row["merchant_id"], row["agent_id"], takeovers.get(row["seq"]))
            return [(merchant_id, row["currency"], Decimal(row["merchant_delta"])),
                    (agent_id, row["currency"], Decimal(row["agent_delta"])),
                    (row["rider_id"], row["currency"], Decimal(row["rider_delta"]))]

        affected: set[tuple[str, str]] = set()
        for row in rows:
            affected |= {(entity_id, currency) for entity_id, currency, _ in attributed(row) if entity_id}
        ledger_sums: dict[tuple[str, str], Decimal] = dict.fromkeys(sorted(affected), Decimal(0))
        for row in conn.execute(
            "SELECT seq, merchant_id, agent_id, rider_id, currency, merchant_delta, agent_delta, rider_delta"
            " FROM ledger_entries ORDER BY seq"
        ):
            for entity_id, currency, delta in attributed(row):
                if (entity_id, currency) in ledger_sums:
                    ledger_sums[(entity_id, currency)] += delta
        for (entity_id, currency), ledger_sum in ledger_sums.items():
            account = conn.execute(
                "SELECT pending, settled, debt, withdrawn_total, pending_withdrawal FROM accounts"
                " WHERE entity_id=? AND currency=?",
                (entity_id, currency),
            ).fetchone()
            # 账户净头寸：欠款是尚未扣到的负头寸；提现中与已提现本金仍是该主体分录挣来的钱
            pools = Decimal(0)
            if account is not None:
                pools = (Decimal(account["pending"]) + Decimal(account["settled"]) + Decimal(account["pending_withdrawal"])
                         + Decimal(account["withdrawn_total"]) - Decimal(account["debt"]))
            if ledger_sum != pools:
                failures.append(f"{entity_id}/{currency} 分录合计 {ledger_sum} ≠ 账户净头寸 {pools}")
        return failures

    # -------------------- #36 查询国家各会计期间状态 --------------------
    def status(self, conn, country: str, as_of=None) -> dict:
        as_of_key = None if as_of is None else tu.key(as_of)
        counts = {row[0]: row[1] for row in conn.execute(
            "SELECT period, COUNT(*) FROM ledger_entries WHERE country=? GROUP BY period", (country,)
        )}
        closed_by_period = {row["period"]: row for row in conn.execute(
            "SELECT period, closed_at FROM closed_periods WHERE country=? ORDER BY period", (country,)
        )}
        periods = []
        for period in sorted(set(counts) | set(closed_by_period)):
            closed = closed_by_period.get(period)
            known_closed = closed is not None and (as_of_key is None or closed["closed_at"] <= as_of_key)
            periods.append({
                "period": period,
                "closed": known_closed,
                "closed_at": tu.fmt_key(closed["closed_at"]) if known_closed else None,
                "entry_count": counts.get(period, 0),
            })
        return {"ok": True, "country": country, "as_of": None if as_of is None else tu.fmt(as_of), "periods": periods}
