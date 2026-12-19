# 提交评分

> 盲评期间严禁读取 `sealed/` 目录，严禁查看 `leaderboard/reviews.jsonl` 或其他评委分数。

请独立阅读 `case-*.md`，每完成一个 case 运行一次 `judge_submit.py`：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "E:\easyz工作室\自媒体\xiaonuo-bench\silicon-rider-xiaonuo\leaderboard\blind\d29a6047cac9" \
  --case-id case-01 \
  --judge-id <你的评委ID> \
  --judge-model <你的模型/姓名> \
  --D1 <0-11> --D2 <0-10> --D3 <0-9> \
  --evidence "[E01] [F02]" \
  --note "<最强反证/备注>"
```

把 `case-01` 换成要提交的 case。同一评委对同一 case 默认仅接受一次提交，重复提交会被拒绝（退出码 2）。

若需确认还缺哪些 case 未提交（只读无泄密，不返回任何分数或其他评委信息）：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "E:\easyz工作室\自媒体\xiaonuo-bench\silicon-rider-xiaonuo\leaderboard\blind\d29a6047cac9" \
  --judge-id <你的评委ID> \
  --check-missing --json
```
