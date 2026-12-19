# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：3276 行（9 个文件）
- **Round 2 代码总行数**：7018 行（13 个文件）
- **Round 3 终局总行数**：9386 行（16 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/app.py` | 267 | 358 | 413 |
| `code/closing_service.py` | — | — | 837 |
| `code/db.py` | 250 | 250 | 250 |
| `code/fx_service.py` | — | — | 174 |
| `code/ledger_service.py` | 535 | 553 | 612 |
| `code/money.py` | 149 | 149 | 149 |
| `code/order_service.py` | 779 | 890 | 931 |
| `code/org_service.py` | 416 | 416 | 609 |
| `code/payout_service.py` | — | — | 793 |
| `code/pricing.py` | 388 | 959 | 959 |
| `code/promo_service.py` | — | 437 | 437 |
| `code/refund_service.py` | — | 749 | 763 |
| `code/report_service.py` | — | 338 | 341 |
| `code/risk_service.py` | — | 988 | 1030 |
| `code/rule_service.py` | 204 | 354 | 354 |
| `code/schema.py` | 288 | 577 | 734 |
