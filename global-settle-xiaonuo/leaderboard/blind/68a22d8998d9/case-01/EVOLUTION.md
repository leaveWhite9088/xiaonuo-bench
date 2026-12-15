# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：2792 行（7 个文件）
- **Round 2 代码总行数**：6043 行（11 个文件）
- **Round 3 终局总行数**：7792 行（18 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/accounting.py` | — | 383 | 387 |
| `code/after_sales.py` | — | 1075 | 1101 |
| `code/app.py` | 259 | 333 | 396 |
| `code/audit_service.py` | — | — | 277 |
| `code/db.py` | 203 | 203 | 203 |
| `code/fx_service.py` | — | — | 157 |
| `code/money.py` | 141 | 141 | 141 |
| `code/order_service.py` | 911 | 968 | 986 |
| `code/org_service.py` | 539 | 539 | 539 |
| `code/payment_service.py` | — | — | 501 |
| `code/period_service.py` | — | — | 123 |
| `code/periods_util.py` | — | — | 42 |
| `code/promo_service.py` | — | 531 | 536 |
| `code/rebate_service.py` | — | — | 256 |
| `code/report_service.py` | — | 524 | 525 |
| `code/schema.py` | 250 | 553 | 701 |
| `code/settle_math.py` | 489 | 793 | 793 |
| `code/transfer_service.py` | — | — | 128 |
