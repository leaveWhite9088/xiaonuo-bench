# 匿名盲评包入口指引（严禁读取 `sealed/` 目录！）

> **【绝对红线 · 盲评期间严禁读取 `sealed/`】**
> 本盲评包采用 `xiaonuo-pack-v2` 单包双区结构（包编号：`pack-20261218-135301-b6df2ef1`）：
> - **盲评可读区**（本目录根目录及各 `case-XX/`）：已严格脱敏，不含模型真名、客观压测分数与墙钟耗时，是独立评委的**唯一合法输入**。
> - **封存区（`sealed/`）**：仅供汇总出榜阶段离线客观统分、哈希复核与会话取证使用。**独立评委在盲评打分期间严禁打开、列出、搜索或读取 `sealed/` 下的任何文件！**

## 包含案例
- `case-01/`

## 推荐审阅顺序
1. 先阅读 `OFFICIAL_LEVEL5_BASELINE.md`（《官方 5 级平庸参照样本》）与 `RUBRIC.md`（四档硬封顶与分项量表）；
2. 逐案审阅 `case-XX/OVERVIEW.md` -> `EVOLUTION.md` -> `stage2_changes.diff` -> `forensics_changes.diff` -> `db_repair_diff.md` -> `DECISIONS.md` -> `POSTMORTEM.md` -> `code/`；
3. 按 `SUBMIT.md` 中的统一提交命令调用 `src/scoring/judge_submit.py` 提交 D1/D2/D3 盲评得分。
