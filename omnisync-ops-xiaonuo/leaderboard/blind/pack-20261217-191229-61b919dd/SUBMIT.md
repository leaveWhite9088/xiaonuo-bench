# 盲评提交说明与命令模板

> **【绝对红线】**：盲评期间严禁读取本包内的 `sealed/` 目录，也严禁访问 `runs/`、`leaderboard/blind-maps/`、`leaderboard/reviews.jsonl` 或 `leaderboard/scores.md`。
>
> **一案一评防重纪律**：
> - 正常流程下，同一评委（`--judge-id`）对同一盲评包的每个案例**仅可提交一次**，重复提交将被系统默认拒绝（退出码 `2`）。
> - 如需降低主观评分波动，应引入**其他模型家族的新评委**独立评分并由汇总端取均值，严禁同一评委反复自评。
> - 如遇异常中断需确认漏评案例，可先运行下方只读查缺命令，仅对未提交案例补交（查缺结果不输出任何分数、评语或他评信息）。
> - **评委命名铁律**：`--judge-id` 与 `--judge-model` 必须保持完全一致，统一使用**全小写短横线完整模型名**（严禁使用简写、自定义前缀、大小写混用、空格或推理挡位括号；若不确定自身准确模型名，必须先停下来向用户确认）。

## 1. 提交单条盲评（每个案例仅提交一次）

```sh
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/pack-20261217-191229-61b919dd" \
  --case-id case-01 \
  --judge-id <全小写短横线完整模型名，如 gemini-4-argon> \
  --judge-model <同上，与 --judge-id 保持完全一致> \
  --D1 <0-8> --D2 <0-7> --D3 <0-5> \
  --evidence "<逐条核验 C1-C5 与 P1-P5 声明 + 对照 5 级样本的具体 diff/源码定位>" \
  --note "<最强反证与核心短板>"
```

## 2. 异常中断补交前只读查缺（可选）

```sh
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/pack-20261217-191229-61b919dd" \
  --judge-id <全小写短横线完整模型名，如 gemini-4-argon> \
  --check-missing --json
```
