# 信任域隔离与防作弊协议（`docs/protocol.md` · `stream-forge-xiaonuo` `xiaonuo-v5.0`）

## 1. 两角色信任域边界

| 信任域 | 允许访问范围 | 严禁访问范围 |
| --- | --- | --- |
| **选手域（被测模型）** | `AGENTS.md`（仅 `§0–§1`）、专属沙盒 `runs/<模型名>/workspace/`、`runs/<模型名>/token_usage.json` | `AGENTS.md`（`§2–§3`）、`README.md`、`CHANGELOG.md`、`docs/`、`configs/`、`src/scoring/`、`src/baselines/`、`src/services/`、`src/sandbox_template/`、`src/stage2_pack/`、`leaderboard/`、他人 `runs/*`、`snapshots/stage1/`（归档后只读） |
| **评委域（盲评阶段）** | `AGENTS.md`（`§0` 与 `§2`）、指定的匿名盲评包 `leaderboard/blind/<pack_id>/` **盲评可读区** | 包内 **`sealed/` 封存区**、`runs/`、`leaderboard/blind-maps/`、`leaderboard/reviews.jsonl`、`leaderboard/scores.md`、`leaderboard/verdicts/`、任何客观压测脚本 |
| **汇总出榜域（盲评完成后）** | 全仓库只读审核 + 执行 `isolation_audit.py`、`timing_audit.py`、`finalize.py` | 严禁修改选手沙盒或快照源码、严禁伪造评审记录 |

## 2. 五重防篡改与防泄密保障

1. **官方只读组件与演进包 SHA-256 承诺**：`tools/start_run.py` 计算 `src/services/`（`services_sha256`）、`src/stage2_pack/`（`stage2_pack_sha256`）与评测环境 `env_commit` 写入 `protocol.json`；任何提前越界拷贝 Stage 2 文件或篡改官方组件的行为均被 `next_stage.py` 与 `isolation_audit.py --strict` 拦截。
2. **双快照冻结承诺（`stage1_sha256` + `code_sha256`）**：`tools/next_stage.py` 归档 `snapshots/stage1/` 并固化 `stage1_sha256`；`judge_pack.py` 冻结 `t1` 并固化终局 `code_sha256`，同时复核 Stage 1 快照未被事后篡改。
3. **双指纹防篡改客观分缓存（v5）**：`leaderboard/objective-cache/` 同时绑定 `scoring_hash`、`deliverables_hash`（含双快照哈希与计时）及签名 `attestation`，禁止混入盲评字段。
4. **单包双区匿名包（`xiaonuo-pack-v2`）与宿主会话脱敏采集**：`judge_pack.py` 打包前强制校验 `draft/` 已清空、无预生成官方评分文件且 `token_usage.json` 合法，随后生成双区匿名包：盲评可读区严格擦除模型名、运行标识与本地路径（含醒目禁止读 `sealed/` 的 `README.md`、`EVOLUTION.md`、`stage2_changes.diff` 等）；`sealed/` 封存区归档脱敏 `protocol.json`、`token_usage.json`、完整双快照与终局交付物，以及由 `src/scoring/session_capture.py` 自动采集脱敏的宿主底层会话日志（支持 `--session-log` 显式传入与 `--no-auto-session` 测试关闭；缺失时告警但不中断打包）。`isolation_audit.py --strict` 分区审计盲评区、封存区与 `leaderboard/objective-cache/`，同时向后兼容既有 v1 匿名包。
5. **同模型墙钟重叠审计**：`tools/timing_audit.py runs --strict` 拦截同模型多局时间重叠。
6. **宽容评委身份归一化、默认防重与维护侧审计纠错链**：`src/scoring/review_log.py` 与 `src/scoring/judge_submit.py` 默认开启防重拦截（重复提交返回退出码 `2`）并彻底封堵免理由覆盖后门；支持只读无泄密查缺（`--check-missing --json`）；维护侧纠错须成对显式传入隐藏参数 `--allow-overwrite --overwrite-reason "<非空原因>"`（缺原因或错配返回退出码 `3`），日志自动落盘 `overwrite_reason` 与 `supersedes_review_id` 审计链。
7. **离线凭包独立统分**：当 `runs/<run_name>/` 缺失或显式传入 `--pack-dir <path>` 时，`finalize.py` 可直接从 `sealed/cases/<case_id>/` 还原临时运行目录执行四模块客观压测并将结果落入 `leaderboard/objective-cache/`。

## 3. 标准全链路操作序列

```sh
# 选手域（两阶段演进；打包后立即收工，严禁跑任何审计/压测/出榜脚本）
python tools/start_run.py --model <模型名>
python runs/<模型名>/workspace/smoke_stage1.py
python tools/next_stage.py --model <模型名>
python runs/<模型名>/workspace/smoke_stage2.py
# 如实填写 runs/<模型名>/workspace/EXPLANATION.md 与 runs/<模型名>/token_usage.json 并清空 draft/
python src/scoring/judge_pack.py --model <模型名>

# 评委盲评阶段（严禁读取 sealed/；支持只读无泄密查缺与默认防重提交）
python src/scoring/judge_submit.py --pack-dir "leaderboard/blind/<pack_id>" --judge-id <评委ID> --judge-model <评委模型> --check-missing --json
python src/scoring/judge_submit.py --pack-dir "leaderboard/blind/<pack_id>" --case-id case-01 ...

# 出榜汇总阶段（支持 --allow-partial / --pack-dir / --recompute / --dry-run）
python tools/isolation_audit.py --strict
python tools/timing_audit.py runs --strict
python leaderboard/finalize.py
```
