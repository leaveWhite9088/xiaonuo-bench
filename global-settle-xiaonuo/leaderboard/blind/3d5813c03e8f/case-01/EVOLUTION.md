# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：1718 行（7 个文件）
- **Round 2 代码总行数**：2885 行（9 个文件）
- **Round 3 终局总行数**：3559 行（10 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/app.py` | 260 | 351 | 416 |
| `code/db.py` | 195 | 195 | 195 |
| `code/ledger_service.py` | 698 | 1159 | 1159 |
| `code/marketing_service.py` | — | 222 | 222 |
| `code/money.py` | 37 | 37 | 37 |
| `code/org_service.py` | 262 | 262 | 262 |
| `code/risk_service.py` | — | 284 | 284 |
| `code/rule_service.py` | 113 | 113 | 113 |
| `code/schema.py` | 153 | 262 | 335 |
| `code/treasury_service.py` | — | — | 536 |
