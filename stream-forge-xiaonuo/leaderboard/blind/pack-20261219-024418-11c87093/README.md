# 盲评评委入口指南（严禁在盲评期间读取 `sealed/` 目录！）

> **最高隔离铁律**：本匿名包（`pack-20261219-024418-11c87093`）采用 `xiaonuo-pack-v2` 单包双区结构。
> - **盲评可读区**（本目录根级文档与 `case-XX/`）：已严格脱敏，不含模型真实身份、客观压测得分或墙钟耗时，供独立评委审阅并提交 D 层盲评打分。
> - **封存区（`sealed/`）**：仅用于盲评全部结束后的离线统分、客观压测与合规取证审计。**盲评期间评委严禁读取、列出或搜索 `sealed/` 内任何文件！**

## 盲评审阅顺序
1. 阅读 `OFFICIAL_LEVEL5_BASELINE.md`（官方 5 级平庸参照样本）与 `RUBRIC.md`（五档硬封顶盲评量表）
2. 审阅各 `case-XX/` 下的 `OVERVIEW.md`、`EVOLUTION.md`、`stage2_changes.diff`、`code_changes.diff`、`EXPLANATION.md` 与 `code/`
3. 参照 `SUBMIT.md` 先执行只读无泄密查缺（`--check-missing`），确认未评案例后再调用 `judge_submit.py` 提交 D1 / D2 / D3
