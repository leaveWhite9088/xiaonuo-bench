# 提交盲评打分

请在完整查看 `STORYBOARD.md`（及 `storyboard/*.png` 截图）与 `code/` 源码后，对每个 `case-XX` 执行一次提交命令（加锁原子追加至中心日志，绝不回显他人评分）：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "E:\easyz工作室\评测产品\creator-hub-xiaonuo\leaderboard\blind\13bb7ba71f98" \
  --case-id case-01 \
  --judge-id <你的评委唯一ID，如 judge-alpha> \
  --judge-model <你的模型标识，如 claude-opus-4> \
  --D1 <0-10> --D2 <0-10> --D3 <0-10> \
  --evidence "[S01][S03][S07][S08][S10] + [code/xxx.js:Lxx]" \
  --note "<指出该作品的最强反证/核心视觉、异步交互或代码工程短板>"
```

若使用过 `tools/judge_probe.py` 进行靶向补测，提交前请确保清空 `draft/` 目录。同一 `judge-id` 对同一 case 的重复提交将被拒绝。
