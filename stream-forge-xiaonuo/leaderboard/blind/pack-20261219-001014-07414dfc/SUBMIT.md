# 盲评查缺与提交命令模板

> 盲评期间严禁读取本包 `sealed/` 目录及 `runs/`、`leaderboard/blind-maps/`、`leaderboard/reviews.jsonl` 等越权路径。

## 1. 只读无泄密查缺（仅显示本评委已评/未评案例，零分数与他评泄露）

```sh
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/pack-20261219-001014-07414dfc" \
  --judge-id <全小写短横线完整评委模型名> \
  --judge-model <与 --judge-id 保持完全一致的评委模型名> \
  --check-missing
```

## 2. 追加提交 D 层盲评得分（默认开启防重拦截，重复提交退出码 2）

```sh
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/pack-20261219-001014-07414dfc" \
  --case-id case-01 \
  --judge-id <全小写短横线完整评委模型名> \
  --judge-model <与 --judge-id 保持完全一致的评委模型名> \
  --D1 <0-8> --D2 <0-7> --D3 <0-5> \
  --evidence "<逐条核验 C1-C5 声明 + 审阅 EVOLUTION.md / stage2_changes.diff 对照官方 5 级样本与五项深水瑕疵的具体源码定位>" \
  --note "<最强反证与核心工程短板>"
```
