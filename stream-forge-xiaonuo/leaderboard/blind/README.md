# 匿名盲评包目录（`leaderboard/blind/`）

本目录存放由 `src/scoring/judge_pack.py` 生成的脱敏匿名盲评包（现行规范为 `xiaonuo-pack-v2` 单包双区结构，同时向后兼容历史 v1 匿名包）。
独立评委在盲评阶段**仅允许阅读指定 `pack-*` 目录内的盲评可读区文件**：
- `README.md`（评委入口指南）
- `OFFICIAL_LEVEL5_BASELINE.md`（官方 5 级平庸参照样本）
- `RUBRIC.md`（五档硬封顶盲评量表）
- `SUBMIT.md`（无泄密查缺与评分追加提交命令模板）
- `case-XX/`（脱敏差异补丁 `code_changes.diff`、`stage2_changes.diff`、`EVOLUTION.md`、`EXPLANATION.md`、客观事实卡 `OVERVIEW.md` 及脱敏源码 `code/`）

> **严禁越界**：`xiaonuo-pack-v2` 匿名包内的 `sealed/` 目录为统分与合规取证封存区，**盲评期间评委严禁读取、列出或搜索 `sealed/` 内任何文件**！盲评可读区严格不含任何模型身份信息、客观压测得分或墙钟耗时。
