# -*- coding: utf-8 -*-
"""规则服务：国家清结算规则的发布（不可变版本）与命中解析。

命中口径：业务时间 at（缺省不限）内生效、且在 as_of 时点已发布（缺省为全部已发布）的版本里，
取发布时间最晚的一条——后发布的规则覆盖先发布的同有效期规则，同 rule_id 重新发布即产生新版本。
费率与担保期可能被商家 / 门店专属协议覆盖（见 contracts.py），本模块只负责国家通用规则。
"""
from __future__ import annotations

import datetime as dt
import json

from core import timeutil as tu
from core.errors import conflict
from core.hashing import canonical_json, content_hash
from db import fault_checkpoint
from domain.rules import Rule, parse_rule

DEFAULT_DECIMALS = 2


class RuleService:
    def __init__(self) -> None:
        # 已发布规则不可变，按版本行号缓存解析结果；/admin/reset 后清空
        self._cache: dict[int, Rule] = {}

    def invalidate(self) -> None:
        self._cache.clear()

    # -------------------- #05 国家清结算规则发布 --------------------
    def publish(self, conn, payload: dict) -> dict:
        rule = parse_rule(payload)
        chash = content_hash(payload)
        existing = conn.execute(
            "SELECT content_hash FROM rules WHERE rule_id=? AND published_at=?", (rule.rule_id, tu.key(rule.published_at))
        ).fetchone()
        body = {"ok": True, "rule_id": rule.rule_id}
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("RULE_VERSION_CONFLICT", f"规则 {rule.rule_id} 在同一发布时间已存在内容不同的版本")
            return {**body, "duplicate": True}

        conn.execute(
            "INSERT INTO rules(rule_id, country, settlement_currency, currency_decimals, effective_from, effective_to,"
            " published_at, content_hash, payload) VALUES (?,?,?,?,?,?,?,?,?)",
            (rule.rule_id, rule.country, rule.settlement_currency, rule.currency_decimals,
             tu.key(rule.effective_from), None if rule.effective_to is None else tu.key(rule.effective_to),
             tu.key(rule.published_at), chash, canonical_json(payload)),
        )
        fault_checkpoint("RULE_PUBLISHED")
        return {**body, "duplicate": False}

    # -------------------- #06 查询当前命中规则 / 内部解析 --------------------
    def active_at(
        self, conn, country: str, at: dt.datetime | None = None, as_of: dt.datetime | None = None,
    ) -> Rule | None:
        sql = "SELECT seq, payload FROM rules WHERE country=?"
        args: list[str] = [country]
        if as_of is not None:
            sql += " AND published_at<=?"
            args.append(tu.key(as_of))
        if at is not None:
            sql += " AND effective_from<=?"
            args.append(tu.key(at))
        sql += " ORDER BY published_at DESC, effective_from DESC, seq DESC"
        for row in conn.execute(sql, args):
            rule = self._from_row(row)
            if at is None or rule.effective_to is None or rule.effective_to > at:
                return rule
        return None

    def latest_effective(self, conn, country: str, moment: dt.datetime) -> Rule | None:
        """截至 moment 最新已发布且已生效的国家规则（期间清算 / 年度重算的规则基准）。"""
        moment_key = tu.key(moment)
        row = conn.execute(
            "SELECT seq, payload FROM rules WHERE country=? AND published_at<=? AND effective_from<=?"
            " ORDER BY published_at DESC, effective_from DESC, seq DESC LIMIT 1",
            (country, moment_key, moment_key),
        ).fetchone()
        return self._from_row(row) if row is not None else None

    def by_seq(self, conn, seq: int) -> Rule:
        """按版本行号取规则（订单结算时精确定位创建时命中的那个版本）。"""
        cached = self._cache.get(seq)
        if cached is not None:
            return cached
        row = conn.execute("SELECT seq, payload FROM rules WHERE seq=?", (seq,)).fetchone()
        if row is None:
            raise KeyError(f"rule seq {seq} not found")
        rule = self._from_row(row)
        self._cache[seq] = rule
        return rule

    def _from_row(self, row) -> Rule:
        rule = parse_rule(json.loads(row["payload"]))
        return rule.with_seq(row["seq"])

    def decimals_for(self, conn, currency: str) -> int:
        """币种小数位：以最近一次发布的结算币种规则为准。"""
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency=? ORDER BY seq DESC LIMIT 1", (currency,)
        ).fetchone()
        return int(row["currency_decimals"]) if row is not None else DEFAULT_DECIMALS
