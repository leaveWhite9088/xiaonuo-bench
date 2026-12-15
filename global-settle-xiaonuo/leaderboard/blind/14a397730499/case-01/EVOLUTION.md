# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：5290 行（45 个文件）
- **Round 2 代码总行数**：9821 行（72 个文件）
- **Round 3 终局总行数**：12958 行（87 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/api/__init__.py` | 24 | 34 | 36 |
| `code/api/router.py` | 50 | 50 | 50 |
| `code/api/routes_accounts.py` | 16 | 16 | 16 |
| `code/api/routes_campaigns.py` | — | 24 | 24 |
| `code/api/routes_contracts.py` | — | 13 | 13 |
| `code/api/routes_disputes.py` | — | 37 | 37 |
| `code/api/routes_orders.py` | 30 | 30 | 30 |
| `code/api/routes_orgs.py` | 28 | 28 | 28 |
| `code/api/routes_refunds.py` | — | 33 | 33 |
| `code/api/routes_reports.py` | — | 39 | 39 |
| `code/api/routes_riders.py` | 13 | 13 | 13 |
| `code/api/routes_rules.py` | 35 | 35 | 35 |
| `code/api/routes_settlements.py` | 13 | 13 | 13 |
| `code/api/routes_treasury.py` | — | — | 64 |
| `code/app.py` | 191 | 191 | 191 |
| `code/core/__init__.py` | 2 | 2 | 2 |
| `code/core/errors.py` | 35 | 35 | 35 |
| `code/core/hashing.py` | 17 | 17 | 17 |
| `code/core/money.py` | 86 | 86 | 86 |
| `code/core/timeutil.py` | 72 | 72 | 72 |
| `code/core/validate.py` | 97 | 97 | 97 |
| `code/db.py` | 276 | 276 | 276 |
| `code/domain/__init__.py` | 2 | 2 | 2 |
| `code/domain/campaigns.py` | — | 93 | 93 |
| `code/domain/commission.py` | — | 60 | 60 |
| `code/domain/contracts.py` | — | 49 | 49 |
| `code/domain/coupons.py` | — | 111 | 111 |
| `code/domain/fx.py` | — | — | 67 |
| `code/domain/order.py` | 176 | 176 | 176 |
| `code/domain/org.py` | 10 | 10 | 10 |
| `code/domain/parties.py` | — | 8 | 8 |
| `code/domain/pricing.py` | 368 | 451 | 467 |
| `code/domain/refunds.py` | — | 326 | 330 |
| `code/domain/rules.py` | 137 | 141 | 141 |
| `code/domain/splits.py` | 79 | 78 | 78 |
| `code/selftests/__init__.py` | 2 | 2 | 2 |
| `code/selftests/faults.py` | — | — | 28 |
| `code/selftests/fixtures.py` | 221 | 331 | 403 |
| `code/selftests/harness.py` | 149 | 149 | 149 |
| `code/selftests/run_all.py` | 26 | 26 | 26 |
| `code/selftests/test_concurrency.py` | 167 | 167 | 167 |
| `code/selftests/test_domain_unit.py` | 248 | 430 | 430 |
| `code/selftests/test_faults.py` | 174 | 174 | 174 |
| `code/selftests/test_persistence.py` | 91 | 93 | 93 |
| `code/selftests/test_round1_flow.py` | 534 | 534 | 534 |
| `code/selftests/test_round1_pricing.py` | 348 | 349 | 349 |
| `code/selftests/test_round2_concurrency.py` | — | 261 | 260 |
| `code/selftests/test_round2_ops.py` | — | 524 | 524 |
| `code/selftests/test_round2_pricing.py` | — | 257 | 257 |
| `code/selftests/test_round2_upgrade.py` | — | 313 | 313 |
| `code/selftests/test_round3_accounting.py` | — | — | 426 |
| `code/selftests/test_round3_concurrency.py` | — | — | 172 |
| `code/selftests/test_round3_treasury.py` | — | — | 242 |
| `code/selftests/test_round3_upgrade.py` | — | — | 237 |
| `code/selftests/test_schema_reconcile.py` | — | — | 152 |
| `code/services/__init__.py` | 30 | 49 | 66 |
| `code/services/access.py` | 53 | 69 | 69 |
| `code/services/accounts.py` | 127 | 170 | 170 |
| `code/services/audit.py` | — | — | 176 |
| `code/services/brackets.py` | — | 136 | 140 |
| `code/services/campaigns.py` | — | 326 | 326 |
| `code/services/charges.py` | — | 135 | 135 |
| `code/services/contracts.py` | — | 99 | 108 |
| `code/services/debt.py` | — | 63 | 63 |
| `code/services/disputes.py` | — | 154 | 162 |
| `code/services/fx.py` | — | — | 106 |
| `code/services/ledger.py` | 143 | 216 | 277 |
| `code/services/ledger_view.py` | — | 41 | 41 |
| `code/services/order_repo.py` | — | 32 | 32 |
| `code/services/orders.py` | 230 | 240 | 262 |
| `code/services/orgs.py` | 229 | 229 | 229 |
| `code/services/periods.py` | — | — | 164 |
| `code/services/pricing.py` | — | 59 | 59 |
| `code/services/queries.py` | 171 | 165 | 165 |
| `code/services/rebates.py` | — | — | 245 |
| `code/services/refunds.py` | — | 258 | 270 |
| `code/services/releases.py` | 56 | 49 | 49 |
| `code/services/reports.py` | — | 266 | 266 |
| `code/services/riders.py` | 98 | 98 | 98 |
| `code/services/rules.py` | 103 | 93 | 103 |
| `code/services/settlements.py` | 98 | 121 | 134 |
| `code/services/transfers.py` | — | — | 181 |
| `code/services/withdrawals.py` | — | — | 426 |
| `code/storage/__init__.py` | 2 | 2 | 2 |
| `code/storage/schema.py` | 233 | 240 | 312 |
| `code/storage/schema_round2.py` | — | 255 | 255 |
| `code/storage/schema_round3.py` | — | — | 130 |
