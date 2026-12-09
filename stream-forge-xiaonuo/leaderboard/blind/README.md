# 匿名盲评包目录（`leaderboard/blind/`）

本目录存放由 `src/scoring/judge_pack.py` 生成的脱敏匿名盲评包。
独立评委在盲评阶段**仅允许阅读指定 `pack-*` 目录内的文件**，其中包含：
- `OFFICIAL_LEVEL5_BASELINE.md`（官方 5 级平庸参照样本）
- `RUBRIC.md`（五档硬封顶盲评量表）
- `SUBMIT.md`（评分追加提交命令模板）
- `case-XX/`（脱敏差异补丁 `code_changes.diff`、`EXPLANATION.md`、客观事实卡 `OVERVIEW.md` 及脱敏源码 `code/`）

盲评包严格不含任何模型身份信息、客观压测得分或墙钟耗时。
