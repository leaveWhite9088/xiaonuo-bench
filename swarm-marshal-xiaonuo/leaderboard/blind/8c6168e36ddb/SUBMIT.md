# 盲评打分提交说明（SUBMIT.md）

1. 请先阅读同目录的 `REFERENCE_LEVEL5.md` 与 `RUBRIC.md`；
2. 逐案阅读 `case-*.md` 及配套 `case-*_code/`，严禁查看仓库其他目录或 `leaderboard/reviews.jsonl`；
3. 每完成一个 case，执行一次提交命令：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "E:\easyz工作室\评测产品\swarm-marshal-xiaonuo\leaderboard\blind\8c6168e36ddb" \
  --case-id case-01 \
  --judge-id <你的评委ID> \
  --judge-model <你的模型名> \
  --D1 <0-10> --D2 <0-10> --D3 <0-10> \
  --surpasses-level5 <yes|no> \
  --grandmaster-tier <yes|no> \
  --evidence "[P01] [B02] [A01] [R01] [M01]" \
  --note "<双标尺对比结论、触发的逐项扣分点及最强反证>"
```

如需查询自己在该盲评包下尚未提交的案卷（不泄露他人打分），可运行：

```sh
python src/scoring/judge_submit.py --pack-dir "E:\easyz工作室\评测产品\swarm-marshal-xiaonuo\leaderboard\blind\8c6168e36ddb" --judge-id <你的评委ID> --judge-model <你的模型名> --check-missing
```

如需修正评分，保持相同 `--judge-id` 重新运行即可（中心日志自动按最新一条实时生效）。
