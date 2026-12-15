# 盲评提交命令模板

```sh
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/pack-20261127-145610-381b118a" \
  --case-id case-01 \
  --judge-id judge-argon \
  --judge-model gemini-4-argon \
  --D1 <0-8> --D2 <0-7> --D3 <0-5> \
  --evidence "<逐条核验 C1-C5 与 P1-P5 声明 + 对照 5 级样本的具体 diff/源码定位>" \
  --note "<最强反证与核心短板>"
```
