# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：2575 行（11 个文件）
- **Round 2 代码总行数**：5569 行（19 个文件）
- **Round 3 终局总行数**：7462 行（26 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/accounts.py` | — | 265 | 265 |
| `code/app.py` | 285 | 385 | 458 |
| `code/audit.py` | — | — | 150 |
| `code/brackets.py` | — | 155 | 156 |
| `code/campaigns.py` | — | 389 | 389 |
| `code/contracts.py` | — | 103 | 103 |
| `code/db.py` | 195 | 195 | 195 |
| `code/disputes.py` | — | 260 | 269 |
| `code/fx.py` | — | — | 89 |
| `code/ledger.py` | 286 | 254 | 259 |
| `code/money.py` | 55 | 55 | 55 |
| `code/orders.py` | 421 | 508 | 527 |
| `code/orgs.py` | 308 | 308 | 308 |
| `code/periods.py` | — | — | 114 |
| `code/rebates.py` | — | — | 231 |
| `code/refunds.py` | — | 486 | 490 |
| `code/reports.py` | — | 277 | 277 |
| `code/rules.py` | 159 | 159 | 159 |
| `code/schema.py` | 192 | 414 | 511 |
| `code/selftest_r1.py` | 389 | 389 | 389 |
| `code/selftest_r2.py` | — | 531 | 531 |
| `code/selftest_r3.py` | — | — | 561 |
| `code/settlement.py` | 253 | 404 | 404 |
| `code/timeutil.py` | 32 | 32 | 32 |
| `code/transfers.py` | — | — | 141 |
| `code/treasury.py` | — | — | 399 |
