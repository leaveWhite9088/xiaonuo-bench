# 信任域隔离与防作弊协议（`docs/protocol.md` · `stream-forge-xiaonuo` `xiaonuo-v5.0`）

## 1. 两角色信任域边界

| 信任域 | 允许访问范围 | 严禁访问范围 |
| --- | --- | --- |
| **选手域（被测模型）** | `AGENTS.md`（仅 `§0–§1`）、专属沙盒 `runs/<模型名>/workspace/`、`runs/<模型名>/token_usage.json` | `AGENTS.md`（`§2–§3`）、`README.md`、`CHANGELOG.md`、`docs/`、`configs/`、`src/scoring/`、`src/baselines/`、`src/services/`、`src/sandbox_template/`、`src/stage2_pack/`、`leaderboard/`、他人 `runs/*`、`snapshots/stage1/`（归档后只读） |
| **评委域（盲评阶段）** | `AGENTS.md`（`§0` 与 `§2`）、指定的匿名盲评包 `leaderboard/blind/<pack_id>/` | `runs/`、`leaderboard/blind-maps/`、`leaderboard/reviews.jsonl`、`leaderboard/scores.md`、`leaderboard/verdicts/`、任何客观压测脚本 |
| **汇总出榜域（盲评完成后）** | 全仓库只读审核 + 执行 `isolation_audit.py`、`timing_audit.py`、`finalize.py` | 严禁修改选手沙盒或快照源码、严禁伪造评审记录 |

## 2. 五重防篡改与防泄密保障

1. **官方只读组件与演进包 SHA-256 承诺**：`tools/start_run.py` 计算 `src/services/`（`services_sha256`）、`src/stage2_pack/`（`stage2_pack_sha256`）与评测环境 `env_commit` 写入 `protocol.json`；任何提前越界拷贝 Stage 2 文件或篡改官方组件的行为均被 `next_stage.py` 与 `isolation_audit.py --strict` 拦截。
2. **双快照冻结承诺（`stage1_sha256` + `code_sha256`）**：`tools/next_stage.py` 归档 `snapshots/stage1/` 并固化 `stage1_sha256`；`judge_pack.py` 冻结 `t1` 并固化终局 `code_sha256`，同时复核 Stage 1 快照未被事后篡改。
3. **双指纹防篡改客观分缓存（v5）**：`leaderboard/objective-cache/` 同时绑定 `scoring_hash`、`deliverables_hash`（含双快照哈希与计时）及签名 `attestation`，禁止混入盲评字段。
4. **盲评包严格脱敏扫描**：`judge_pack.py` 自动擦除模型名、运行标识与本地路径，导出 `EVOLUTION.md` 与 `stage2_changes.diff`；`isolation_audit.py --strict` 反向扫描拦截泄密。
5. **同模型墙钟重叠审计**：`tools/timing_audit.py --strict` 拦截同模型多局时间重叠。
6. **宽容评委身份归一化与防换名重评**：`src/scoring/review_log.py` 与 `src/scoring/judge_submit.py` 在提交防重、只读无泄密查缺（`--check-missing`）与汇总去重（`dedupe_latest`）中统一对评委标识与非人工模型名做宽容归一化（转小写、剥离 `judge/reviewer/blind/评委/评审` 等角色前后缀与 8 位/ISO 日期戳、拼接字母骨架与排序后版本号段），既归并同评委多种写法与换名重评，又严格区分不同模型、不同版本与不同人工评委。

## 3. 标准全链路操作序列

```sh
# 选手域（两阶段演进）
python tools/start_run.py --model <模型名>
python runs/<模型名>/workspace/smoke_stage1.py
python tools/next_stage.py --model <模型名>
python runs/<模型名>/workspace/smoke_stage2.py
python src/scoring/judge_pack.py --model <模型名>

# 评委盲评阶段（支持只读无泄密查缺与宽容防重提交）
python src/scoring/judge_submit.py --pack-dir "leaderboard/blind/<pack_id>" --judge-id <评委ID> --judge-model <评委模型> --check-missing
python src/scoring/judge_submit.py --pack-dir "leaderboard/blind/<pack_id>" --case-id case-01 ...

# 出榜汇总阶段
python tools/isolation_audit.py --strict
python tools/timing_audit.py runs --strict
python leaderboard/finalize.py
```
