# Leaderboard 目录与信任域隔离规范

- `blind/<pack_id>/`：双区匿名包（`xiaonuo-pack-v2`，向下兼容既有 v1 历史包）：
  - **盲评可读区**（`README.md`、`RUBRIC.md`、`REFERENCE_LEVEL5.md`、`SUBMIT.md`、`pack.json`、`case-*.md`、`case-*_code/`）：唯一可交付给独立评委的脱敏材料；
  - **`sealed/` 封存区**：仅供汇总出榜侧（`finalize.py`）与合规审计（`isolation_audit.py`）使用，归档脱敏 `protocol.json`、`token_usage.json`、可离线还原压测的 `deliverables/` 及脱敏宿主底层会话日志 `session/`；**盲评期间评委严禁读取 `sealed/` 目录！**
- `blind-maps/`：模型身份与 `pack_id/case_id` 的私有映射，**严禁对评委和选手暴露**。
- `reviews.jsonl`：中心化追加式盲评日志，评委仅通过 `src/scoring/judge_submit.py` 写入（默认开启防重拦截，退出码 `2`；维护侧显式更正须成对传 `--allow-overwrite --overwrite-reason` 并写入 `supersedes_review_id` 审计链），**严禁评委读取他人打分**。
- `objective-cache/`：经双指纹防篡改签名的纯客观分（A/B/C）缓存（严禁含 D 层盲评字段）。
- `verdicts/`：由 `leaderboard/finalize.py` 合成的各模型终局裁决留档。
- `scores.md`：由 `leaderboard/finalize.py` 唯一写入的官方总排行榜。
