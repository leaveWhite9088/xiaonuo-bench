# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：2527 行（12 个文件）
- **Round 2 代码总行数**：4798 行（19 个文件）
- **Round 3 终局总行数**：6147 行（25 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/account_service.py` | 154 | 154 | 154 |
| `code/api.py` | 86 | 163 | 213 |
| `code/app.py` | 194 | 211 | 230 |
| `code/audit.py` | — | — | 159 |
| `code/brackets.py` | — | 142 | 142 |
| `code/campaigns.py` | — | 282 | 282 |
| `code/charges.py` | — | 168 | 168 |
| `code/contracts.py` | — | 113 | 113 |
| `code/db.py` | 195 | 195 | 195 |
| `code/disputes.py` | — | 192 | 204 |
| `code/fx.py` | — | — | 115 |
| `code/ledger.py` | 213 | 297 | 305 |
| `code/money.py` | 114 | 114 | 114 |
| `code/order_service.py` | 502 | 654 | 672 |
| `code/period_router.py` | — | — | 121 |
| `code/permissions.py` | 298 | 314 | 314 |
| `code/pricing.py` | 301 | 448 | 448 |
| `code/rebates.py` | — | — | 215 |
| `code/refunds.py` | — | 393 | 400 |
| `code/reports.py` | — | 223 | 223 |
| `code/rules_engine.py` | 165 | 227 | 227 |
| `code/schema.py` | 263 | 466 | 575 |
| `code/timeutil.py` | 42 | 42 | 42 |
| `code/transfers.py` | — | — | 145 |
| `code/withdrawals.py` | — | — | 371 |
