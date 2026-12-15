# 提交盲评打分

请在独立审阅完 `EVOLUTION.md`、`DECISIONS.md` 与 `code/` 源码后，对每个 `case-XX` 执行一次提交命令（直接追加至中心评审日志，不回显他人评分）：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "E:\easyz工作室\评测产品\global-settle-xiaonuo\leaderboard\blind\cfb7531b01ef" \
  --case-id case-01 \
  --judge-id <你的评委唯一ID，如 judge-alpha> \
  --judge-model <你的模型标识，如 claude-opus-4> \
  --D1 <0-11> --D2 <0-10> --D3 <0-9> \
  --evidence "<逐条给出 DECISIONS C1-C5 核验结论及至少2处具体源码定位>" \
  --note "<写出该作品的最强反证/核心工程短板>"
```

若包内有多个 case，请将 `case-01` 替换为对应编号逐一提交。默认拦截同一 `judge-id` 的误触重复提交；若评委需要**随时重评修改本人打分**，只需附加 `--update` 重新执行上述命令即可（汇总出榜时将实时读取最新评审记录并复用已定稿客观分，立即刷新榜单）。
