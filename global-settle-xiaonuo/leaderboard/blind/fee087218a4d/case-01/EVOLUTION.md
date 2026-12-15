# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：1022 行（9 个文件）
- **Round 2 代码总行数**：1731 行（13 个文件）
- **Round 3 终局总行数**：2596 行（19 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/annual.py` | — | — | 108 |
| `code/app.py` | 127 | 129 | 130 |
| `code/audit.py` | — | — | 81 |
| `code/catalog.py` | 145 | 171 | 178 |
| `code/core.py` | 121 | 121 | 126 |
| `code/db.py` | 195 | 195 | 195 |
| `code/fx.py` | — | — | 33 |
| `code/ledger.py` | 86 | 94 | 109 |
| `code/orders.py` | 131 | 141 | 153 |
| `code/ownership.py` | — | — | 60 |
| `code/periods.py` | — | — | 40 |
| `code/pricing.py` | 77 | 106 | 125 |
| `code/promotions.py` | — | 110 | 110 |
| `code/refunds.py` | — | 173 | 182 |
| `code/reports.py` | — | 125 | 129 |
| `code/risk.py` | — | 128 | 136 |
| `code/schema.py` | 46 | 81 | 127 |
| `code/test_settle.py` | 94 | 157 | 387 |
| `code/treasury.py` | — | — | 187 |
