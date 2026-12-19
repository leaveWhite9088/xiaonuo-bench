# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：2815 行（9 个文件）
- **Round 2 代码总行数**：5614 行（11 个文件）
- **Round 3 终局总行数**：7372 行（12 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/app.py` | 248 | 323 | 370 |
| `code/campaign_service.py` | — | 408 | 408 |
| `code/db.py` | 195 | 195 | 195 |
| `code/decimal_utils.py` | 111 | 111 | 111 |
| `code/finance_service.py` | — | 936 | 1162 |
| `code/ledger_service.py` | 372 | 530 | 574 |
| `code/order_service.py` | 566 | 1037 | 1056 |
| `code/org_service.py` | 439 | 439 | 628 |
| `code/rule_service.py` | 218 | 385 | 385 |
| `code/schema.py` | 284 | 527 | 691 |
| `code/settlement_engine.py` | 382 | 723 | 725 |
| `code/treasury_service.py` | — | — | 1067 |
