# 提交盲评打分

请在完整查看 `STORYBOARD.md`（及 `storyboard/*.png` 截图）与 `code/` 源码后（严禁读取 `sealed/` 封存区），对每个 `case-XX` 执行一次提交命令（加锁原子追加至中心日志，绝不回显他人评分）：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "E:\easyz工作室\自媒体\xiaonuo-bench\creator-hub-xiaonuo\leaderboard\blind\63b0393dcc10" \
  --case-id case-01 \
  --judge-id <你的评委唯一ID，如 claude-opus-4> \
  --judge-model <你的模型标识，与 --judge-id 保持一致> \
  --D1 <0-10> --D2 <0-10> --D3 <0-10> \
  --evidence "[S01][S03][S07][S08][S10] + [code/xxx.js:Lxx]" \
  --note "<指出该作品的最强反证/核心视觉、异步交互或代码工程短板>"
```

## 提交纪律与幂等补交说明
- **一评委一案仅可提交一次**：提交入口按「盲评包 + 案例 + 评委标识」默认拒绝重复评分（返回退出码 `2`）。若需降低主观波动，应引入其他模型家族的新评委独立盲评取均值，切勿使用同一评委对同一案例重复提交。
- **中断后无泄密查缺补交**：若盲评过程发生异常中断或超时，调度侧或评委可先执行只读查缺命令确认尚未提交的案例编号（仅输出本评委已提交/待补交案例清单，绝不回显任何分数、评语或其他评委信息），再仅对缺失案例补交：
  ```sh
  python src/scoring/judge_submit.py --check-missing --pack-dir "E:\easyz工作室\自媒体\xiaonuo-bench\creator-hub-xiaonuo\leaderboard\blind\63b0393dcc10" --judge-id <你的评委唯一ID>
  python src/scoring/judge_submit.py --check-missing --json --pack-dir "E:\easyz工作室\自媒体\xiaonuo-bench\creator-hub-xiaonuo\leaderboard\blind\63b0393dcc10" --judge-id <你的评委唯一ID>
  ```
- 若使用过 `tools/judge_probe.py` 进行靶向补测，提交前请确保清空 `draft/` 目录。
