# 提交盲评打分

请在独立审阅完 `EVOLUTION.md`、`DECISIONS.md` 与 `code/` 源码后，对每个 `case-XX` 执行一次提交命令（直接追加至中心评审日志，不回显他人评分）：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "E:\easyz工作室\自媒体\xiaonuo-bench\global-settle-xiaonuo\leaderboard\blind\3d5813c03e8f" \
  --case-id case-01 \
  --judge-id <你的评委唯一ID，如 judge-alpha> \
  --judge-model <你的模型标识，如 claude-opus-4> \
  --D1 <0-11> --D2 <0-10> --D3 <0-9> \
  --evidence "<逐条给出 DECISIONS C1-C5 核验结论及至少2处具体源码定位>" \
  --note "<写出该作品的最强反证/核心工程短板>"
```

## 防重纪律与中断补交查缺
- **默认一评委一案一评**：提交入口按 `(pack_id, case_id, judge_id)` 作为唯一键，正常流程同一评委对同一案例**仅可提交一次**，重复提交将被默认拒绝。
- **降低主观波动的正确做法**：如需平抑主观评审波动，应引入**其他模型家族的新评委**独立盲评后在汇总阶段取均值，切勿让同一评委对同一案例自评多遍。
- **异常中断前先查缺再补交**：若包内有多个 case 且评审过程中发生超时或中断，请先执行只读查缺命令确认本人尚未提交的案例编号，再仅对缺失案例补交（该命令仅输出本人已提交/未提交清单，严禁输出任何分数、评语或其他评委信息）：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "E:\easyz工作室\自媒体\xiaonuo-bench\global-settle-xiaonuo\leaderboard\blind\3d5813c03e8f" \
  --judge-id <你的评委唯一ID> \
  --check-missing
```
