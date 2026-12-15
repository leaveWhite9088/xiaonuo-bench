# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：2601 行（8 个文件）
- **Round 2 代码总行数**：5364 行（13 个文件）
- **Round 3 终局总行数**：7201 行（16 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/app.py` | 294 | 418 | 495 |
| `code/campaign_service.py` | — | 376 | 376 |
| `code/contract_service.py` | — | 375 | 375 |
| `code/db.py` | 195 | 195 | 195 |
| `code/fx_service.py` | — | — | 132 |
| `code/ledger_service.py` | 271 | 342 | 481 |
| `code/money.py` | 107 | 107 | 107 |
| `code/order_service.py` | 784 | 926 | 934 |
| `code/org_service.py` | 380 | 380 | 521 |
| `code/period_service.py` | — | — | 650 |
| `code/refund_service.py` | — | 680 | 690 |
| `code/report_service.py` | — | 303 | 303 |
| `code/risk_service.py` | — | 413 | 420 |
| `code/rule_service.py` | 322 | 374 | 374 |
| `code/schema.py` | 248 | 475 | 624 |
| `code/treasury_service.py` | — | — | 524 |
