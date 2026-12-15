# 提交评分

请独立阅读 case-*.md，不要查看 leaderboard/reviews.jsonl 或其他评委分数。
每完成一个 case，运行一次 judge_submit.py：

python src/scoring/judge_submit.py \
  --pack-dir "E:\easyz工作室\自媒体\xiaonuo-bench\silicon-rider-xiaonuo\leaderboard\blind\faa4aff3343c" \
  --case-id case-01 \
  --judge-id <你的评委ID> \
  --judge-model <你的模型/姓名> \
  --D1 <0-11> --D2 <0-10> --D3 <0-9> \
  --evidence "[E01] [F02]" \
  --note "<最强反证/备注>"

把 case-01 换成要提交的 case。同一评委对同一 case 默认仅接受一次提交，重复提交会被拒绝；若需确认还缺哪些 case 未提交，可运行 `--check-missing`（不返回任何分数）。
