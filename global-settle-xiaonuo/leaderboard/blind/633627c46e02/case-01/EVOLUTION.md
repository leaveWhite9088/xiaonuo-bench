# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：2595 行（13 个文件）
- **Round 2 代码总行数**：5136 行（20 个文件）
- **Round 3 终局总行数**：6710 行（25 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/app.py` | 266 | 349 | 408 |
| `code/auditservice.py` | — | — | 134 |
| `code/bracketservice.py` | — | 147 | 147 |
| `code/calc.py` | 263 | 338 | 338 |
| `code/campaignservice.py` | — | 123 | 123 |
| `code/coupon.py` | — | 195 | 195 |
| `code/db.py` | 195 | 195 | 195 |
| `code/disputeservice.py` | — | 327 | 346 |
| `code/errors.py` | 33 | 33 | 33 |
| `code/ledger.py` | 107 | 189 | 236 |
| `code/money.py` | 56 | 56 | 56 |
| `code/orderservice.py` | 370 | 488 | 539 |
| `code/orgservice.py` | 275 | 275 | 275 |
| `code/periodservice.py` | — | — | 267 |
| `code/reconservice.py` | — | — | 273 |
| `code/refundservice.py` | — | 443 | 449 |
| `code/reportservice.py` | — | 300 | 300 |
| `code/ruleservice.py` | 168 | 265 | 265 |
| `code/schema.py` | 208 | 318 | 407 |
| `code/selfcheck.py` | 373 | 374 | 374 |
| `code/selfcheck_round2.py` | — | 420 | 420 |
| `code/selfcheck_round3.py` | — | — | 372 |
| `code/settleservice.py` | 238 | 258 | 258 |
| `code/timeutil.py` | 43 | 43 | 43 |
| `code/treasuryservice.py` | — | — | 257 |
