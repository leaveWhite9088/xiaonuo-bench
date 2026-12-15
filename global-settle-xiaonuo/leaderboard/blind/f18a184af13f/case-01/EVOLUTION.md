# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：3671 行（12 个文件）
- **Round 2 代码总行数**：7159 行（20 个文件）
- **Round 3 终局总行数**：9211 行（27 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/app.py` | 265 | 360 | 424 |
| `code/audit.py` | — | — | 225 |
| `code/brackets.py` | — | 174 | 174 |
| `code/campaigns.py` | — | 379 | 379 |
| `code/charges.py` | — | 185 | 185 |
| `code/contracts.py` | — | 128 | 128 |
| `code/db.py` | 195 | 195 | 195 |
| `code/disputes.py` | — | 239 | 239 |
| `code/fx.py` | — | — | 155 |
| `code/ledger.py` | 403 | 521 | 554 |
| `code/money.py` | 97 | 97 | 97 |
| `code/orders.py` | 502 | 705 | 717 |
| `code/orgs.py` | 429 | 429 | 440 |
| `code/periods.py` | — | — | 178 |
| `code/pricing.py` | 492 | 639 | 656 |
| `code/rebates.py` | — | — | 211 |
| `code/refunds.py` | — | 578 | 578 |
| `code/reports.py` | — | 306 | 306 |
| `code/rules.py` | 169 | 169 | 169 |
| `code/schema.py` | 304 | 502 | 614 |
| `code/selfcheck.py` | 519 | 529 | 529 |
| `code/selfcheck_r2.py` | — | 592 | 592 |
| `code/selfcheck_r3.py` | — | — | 430 |
| `code/service.py` | 218 | 354 | 396 |
| `code/timeutil.py` | 78 | 78 | 78 |
| `code/transfers.py` | — | — | 139 |
| `code/withdrawals.py` | — | — | 423 |
