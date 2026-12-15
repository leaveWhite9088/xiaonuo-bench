# 盲评提交命令模板

```sh
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/pack-20261204-123038-a9532b7d" \
  --case-id case-01 \
  --judge-id <你的评委唯一ID> \
  --judge-model <你的评委模型名称> \
  --D1 <0-8> --D2 <0-7> --D3 <0-5> \
  --evidence "<逐条核验 C1-C5 声明 + 审阅 EVOLUTION.md / stage2_changes.diff 对照官方 5 级样本与五项深水瑕疵的具体源码定位>" \
  --note "<最强反证与核心工程短板>"
```
