# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：1756 行（10 个文件）
- **Round 2 代码总行数**：3423 行（17 个文件）
- **Round 3 终局总行数**：4503 行（24 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/acct_periods.py` | — | — | 84 |
| `code/app.py` | 270 | 359 | 421 |
| `code/audit.py` | — | — | 95 |
| `code/campaigns.py` | — | 173 | 173 |
| `code/contracts.py` | — | 70 | 70 |
| `code/db.py` | 195 | 195 | 195 |
| `code/disputes.py` | — | 197 | 202 |
| `code/funds.py` | — | 104 | 105 |
| `code/fx.py` | — | — | 70 |
| `code/ledger.py` | 178 | 182 | 193 |
| `code/money.py` | 105 | 105 | 105 |
| `code/orders.py` | 310 | 347 | 364 |
| `code/orgs.py` | 212 | 212 | 212 |
| `code/pricing.py` | 147 | 224 | 224 |
| `code/rebates.py` | — | — | 118 |
| `code/refunds.py` | — | 308 | 315 |
| `code/reports.py` | — | 257 | 257 |
| `code/rules.py` | 103 | 103 | 103 |
| `code/schema.py` | 82 | 164 | 199 |
| `code/test_own.py` | 154 | 154 | 154 |
| `code/test_round2.py` | — | 269 | 269 |
| `code/test_round3.py` | — | — | 223 |
| `code/transfers.py` | — | — | 90 |
| `code/withdrawals.py` | — | — | 262 |
