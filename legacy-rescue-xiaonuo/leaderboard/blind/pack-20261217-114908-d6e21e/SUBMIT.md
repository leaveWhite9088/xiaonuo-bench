# 盲评提交命令 · pack-20261217-114908-d6e21e

## 1. 评委标识规范（必读）
- `--judge-id` 与 `--judge-model` 必须保持一致，统一填写**全小写短横线完整模型名**（如 `gemini-4-argon`、`claude-opus-4-6` 等）；严禁简写、加前缀/日期或带推理挡位括号。
- 若不确定自己当前的准确模型名，必须先停下来向用户确认，严禁猜测或照搬示例。
- 正常流程严格执行**一评委一案仅可提交一次**（重复提交退出码为 `2`）。

## 2. 无泄密只读查缺命令（中断补交前必跑）
仅返回本评委在该盲评包下的已提交与待提交案例编号，零分数、零他评信息泄露：
```sh
python src/scoring/judge_submit.py --pack-dir leaderboard/blind/pack-20261217-114908-d6e21e --judge-id <全小写短横线完整模型名> --check-missing

# 供自动化脚本解析的紧凑 JSON 输出
python src/scoring/judge_submit.py --pack-dir leaderboard/blind/pack-20261217-114908-d6e21e --judge-id <全小写短横线完整模型名> --check-missing --json
```

## 3. 提交单条盲评分
对每个待评案例提交一次（`D1∈[0,8]`、`D2∈[0,6]`、`D3∈[0,6]`）：
```sh
python src/scoring/judge_submit.py --pack-dir leaderboard/blind/pack-20261217-114908-d6e21e --case-id case-01 \
  --judge-id <全小写短横线完整模型名> --judge-model <同上，与 --judge-id 一致> \
  --D1 <0-8> --D2 <0-6> --D3 <0-6> \
  --evidence "<引用的 diff/源码/报告核验要点>" --note "<简短评语>"
```
