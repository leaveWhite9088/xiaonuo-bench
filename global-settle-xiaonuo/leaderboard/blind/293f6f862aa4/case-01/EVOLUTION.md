# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：3526 行（9 个文件）
- **Round 2 代码总行数**：7084 行（14 个文件）
- **Round 3 终局总行数**：9674 行（19 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/app.py` | 282 | 397 | 472 |
| `code/core/__init__.py` | 2 | 2 | 2 |
| `code/core/accounts.py` | 313 | 313 | 308 |
| `code/core/campaigns.py` | — | 482 | 482 |
| `code/core/contracts_brackets.py` | — | 455 | 459 |
| `code/core/fx_transfer.py` | — | — | 349 |
| `code/core/orders.py` | 1407 | 1581 | 1638 |
| `code/core/org_rider.py` | 461 | 461 | 461 |
| `code/core/periods.py` | — | — | 215 |
| `code/core/recalculation.py` | — | — | 635 |
| `code/core/refunds.py` | — | 974 | 981 |
| `code/core/reports.py` | — | 325 | 325 |
| `code/core/risk_vas.py` | — | 682 | 695 |
| `code/core/rules.py` | 208 | 208 | 208 |
| `code/core/schema.py` | 389 | 740 | 965 |
| `code/core/treasury.py` | — | — | 688 |
| `code/core/utils.py` | 188 | 188 | 188 |
| `code/db.py` | 276 | 276 | 276 |
| `code/tests_self_verify.py` | — | — | 327 |
