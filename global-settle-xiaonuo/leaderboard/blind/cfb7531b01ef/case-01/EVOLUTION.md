# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：3124 行（9 个文件）
- **Round 2 代码总行数**：6159 行（13 个文件）
- **Round 3 终局总行数**：8185 行（16 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/app.py` | 268 | 381 | 447 |
| `code/campaigns.py` | — | 392 | 392 |
| `code/db.py` | 216 | 216 | 216 |
| `code/disputes.py` | — | 503 | 529 |
| `code/fx.py` | — | — | 156 |
| `code/ledger.py` | 444 | 526 | 598 |
| `code/money.py` | 129 | 129 | 138 |
| `code/orders.py` | 854 | 924 | 966 |
| `code/orgs.py` | 392 | 392 | 598 |
| `code/periods.py` | — | — | 163 |
| `code/pricing.py` | 373 | 526 | 526 |
| `code/refunds.py` | — | 854 | 871 |
| `code/reports.py` | — | 532 | 1049 |
| `code/rules.py` | 214 | 347 | 347 |
| `code/schema.py` | 234 | 437 | 596 |
| `code/treasury.py` | — | — | 593 |
