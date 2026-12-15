# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：3152 行（13 个文件）
- **Round 2 代码总行数**：6268 行（19 个文件）
- **Round 3 终局总行数**：8195 行（24 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/app.py` | 183 | 212 | 230 |
| `code/audit.py` | — | — | 153 |
| `code/campaigns.py` | — | 294 | 294 |
| `code/contracts.py` | — | 98 | 98 |
| `code/db.py` | 195 | 195 | 195 |
| `code/errors.py` | 37 | 37 | 37 |
| `code/fiscal.py` | — | — | 50 |
| `code/fx.py` | — | — | 104 |
| `code/ledger.py` | 267 | 369 | 391 |
| `code/migrations.py` | 238 | 407 | 502 |
| `code/money.py` | 83 | 83 | 83 |
| `code/orders.py` | 84 | 91 | 91 |
| `code/org.py` | 237 | 237 | 237 |
| `code/periods.py` | — | 167 | 402 |
| `code/pricing.py` | 353 | 567 | 567 |
| `code/refunds.py` | — | 523 | 545 |
| `code/reports.py` | — | 269 | 269 |
| `code/risk.py` | — | 281 | 292 |
| `code/rules.py` | 188 | 188 | 188 |
| `code/selftest.py` | 630 | 1305 | 1832 |
| `code/service.py` | 597 | 885 | 1025 |
| `code/timeutil.py` | 60 | 60 | 60 |
| `code/transfers.py` | — | — | 163 |
| `code/withdrawals.py` | — | — | 387 |
