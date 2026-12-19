# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：3365 行（9 个文件）
- **Round 2 代码总行数**：6617 行（12 个文件）
- **Round 3 终局总行数**：8448 行（14 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/app.py` | 256 | 332 | 382 |
| `code/closing_service.py` | — | — | 558 |
| `code/db.py` | 196 | 196 | 196 |
| `code/ledger_service.py` | 468 | 632 | 678 |
| `code/money.py` | 236 | 236 | 236 |
| `code/order_service.py` | 856 | 1506 | 1603 |
| `code/org_service.py` | 393 | 393 | 393 |
| `code/promo_service.py` | — | 555 | 555 |
| `code/report_service.py` | — | 295 | 295 |
| `code/risk_service.py` | — | 649 | 681 |
| `code/rule_service.py` | 215 | 215 | 215 |
| `code/schema.py` | 353 | 839 | 1039 |
| `code/settlement_calc.py` | 392 | 769 | 769 |
| `code/treasury_service.py` | — | — | 848 |
