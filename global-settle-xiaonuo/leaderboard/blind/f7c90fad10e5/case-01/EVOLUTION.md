# 三轮增量代码结构演进轨迹 · case-01

> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。

- **解锁轮次进度**：第 3 / 3 轮
- **Round 1 代码总行数**：764 行（5 个文件）
- **Round 2 代码总行数**：1200 行（8 个文件）
- **Round 3 终局总行数**：1667 行（11 个文件）

## 各模块跨轮行数演进矩阵

| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |
| --- | ---: | ---: | ---: |
| `code/app.py` | 136 | 136 | 136 |
| `code/closing.py` | — | — | 131 |
| `code/db.py` | 195 | 195 | 195 |
| `code/journal.py` | 80 | 87 | 139 |
| `code/kernel.py` | 209 | 209 | 216 |
| `code/orders.py` | 144 | 150 | 161 |
| `code/pricing.py` | — | 129 | 129 |
| `code/reports.py` | — | 112 | 112 |
| `code/service.py` | — | 182 | 186 |
| `code/test_invariants.py` | — | — | 133 |
| `code/treasury.py` | — | — | 129 |
