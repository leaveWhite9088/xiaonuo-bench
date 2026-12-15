# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：2528 行（12 个文件）
- **Round 2 代码总行数**：4938 行（19 个文件）
- **Round 3 终局总行数**：6541 行（24 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/accounts.py` | 249 | 384 | 407 |
| `code/app.py` | 190 | 217 | 237 |
| `code/audit.py` | — | — | 164 |
| `code/campaigns.py` | — | 259 | 265 |
| `code/common.py` | 82 | 82 | 97 |
| `code/contracts.py` | — | 96 | 96 |
| `code/db.py` | 195 | 195 | 195 |
| `code/fx.py` | — | — | 119 |
| `code/money.py` | 91 | 91 | 94 |
| `code/orders.py` | 406 | 510 | 522 |
| `code/orgs.py` | 310 | 310 | 310 |
| `code/periods.py` | — | 125 | 384 |
| `code/pricing.py` | 326 | 506 | 513 |
| `code/refunds.py` | — | 401 | 441 |
| `code/reports.py` | — | 230 | 230 |
| `code/risk.py` | — | 272 | 290 |
| `code/rules.py` | 140 | 140 | 140 |
| `code/schema.py` | 238 | 419 | 520 |
| `code/selfcheck.py` | 235 | 235 | 235 |
| `code/selfcheck_round2.py` | — | 338 | 338 |
| `code/selfcheck_round3.py` | — | — | 343 |
| `code/service.py` | 66 | 128 | 167 |
| `code/transfers.py` | — | — | 100 |
| `code/treasury.py` | — | — | 334 |
