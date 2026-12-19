# 提交 D 层盲评评分

> **隔离提醒**：严禁读取本包内的 `sealed/` 目录或包外任何评分/映射文件。

独立审阅完 `OFFICIAL_LEVEL5_BASELINE.md`、`code_changes.diff`、`EXPLANATION.md` 与 `code/` 后，请在仓库根目录执行以下命令提交评分（只追加写入中心日志，不显示他人评分）：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/b323363fcc41" \
  --case-id case-01 \
  --judge-id <你的评委唯一ID，全小写短横线完整模型名> \
  --judge-model <同上，与 --judge-id 保持完全一致> \
  --D1 <0-11> --D2 <0-10> --D3 <0-9> \
  --evidence "<逐条给出 EXPLANATION C1-C5 核验结论 + 对照 5 级样本的具体补丁/源码定位>" \
  --note "<指出该作品的最强反证与核心工程短板>"
```

## 中断/超时补交前无泄密查缺（调度侧只读）

若评委中途异常中断或超时，补交前请先执行无泄密查缺（可加 `--json` 输出紧凑 JSON），仅补交未提交案例：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/b323363fcc41" \
  --judge-id <你的评委唯一ID> \
  --check-missing --json
```

> **防重与独立盲评规则**：
> - 正常流程遵循 **一评委一案仅可提交一次**，脚本默认按「盲评包 + 案例 + 评委标识」作为唯一键拒绝重复提交（退出码 `2`）；
> - 若需降低主观评审波动，应引入**其他模型家族的新评委**独立盲评并由汇总引擎取均值，而不是同一评委反复自评覆盖。
