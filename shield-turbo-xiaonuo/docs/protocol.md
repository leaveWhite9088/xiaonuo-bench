# 信任域隔离与同仓流转协议（docs/protocol.md · xiaonuo-v3.0 / 统一双区契约版）

## 1. 两角色信任域划分

`shield-turbo-xiaonuo` 采用无外部主控台的**同仓双信任域闭环架构**：

1. **选手域（Contestant Domain）**：
   - 入口：仅阅读 `AGENTS.md` 的 `§0–§1`，执行 `python tools/start_run.py --model <模型名>`（同步生成标准 8 字段 `runs/<模型名>/token_usage.json`）。
   - 沙盒边界：工作范围严格限定于 `runs/<模型名>/workspace/`。公开脚本 `smoke_check.py` 仅包含小规模正常业务回归检查，不暴露高压数据集、红队载荷或任何性能/安全得分。
   - 冻结交卷：填写 `EXPLANATION.md` 与 `token_usage.json` 并清空 `draft/` 后，执行 `python src/scoring/judge_pack.py --model <模型名>`（支持 `--model` / `--model-id` / `--runs` / `--session-log` / `--no-auto-session` / `--repack`）。脚本会核验 `draft/` 为空与 `token_usage.json` 合法，打下 `t1`、固化 `code_sha256` 承诺，生成 `xiaonuo-pack-v2` 双区匿名包 `leaderboard/blind/<pack_id>/` 与私有映射 `leaderboard/blind-maps/<model_id>.<pack_id>.blind-map.json`。**选手打包后立即收工，严禁运行任何审计、评分或出榜脚本。**

2. **评委与汇总域（Judge & Finalizer Domain）**：
   - **盲评阶段**：独立评委**仅允许读取 `leaderboard/blind/<pack_id>/` 的盲评可读区**（内含 `README.md`、`OFFICIAL_LEVEL5_BASELINE.md`、`RUBRIC.md`、`SUBMIT.md`、`code_changes.diff`、`EXPLANATION.md` 与脱敏 `code/`，不含模型真名、加速比、客观分或耗时），**严禁打开包内 `sealed/` 封存区**，通过 `judge_submit.py` 追加 D1/D2/D3 至 `leaderboard/reviews.jsonl`。
   - **汇总阶段**：运行 `tools/isolation_audit.py --strict`、`tools/timing_audit.py runs --strict` 与 `leaderboard/finalize.py`。当 `runs/<run_name>/` 缺失或传入 `--pack-dir <path>` 时，`finalize.py` 可直接从 `leaderboard/blind/<pack_id>/sealed/cases/<case_id>/` 还原临时运行目录离线完成客观统分并将结果写入 `leaderboard/objective-cache/`。

## 2. 双区匿名包（`xiaonuo-pack-v2`）与会话脱敏采集协议

1. **盲评可读区**：沿用既有脱敏差异补丁、阐述文档与脱敏源码，`README.md` 首行醒目声明严禁读取 `sealed/`，`pack.json` 标明 `"format_version": "xiaonuo-pack-v2"`、`"sealed_dir": "sealed"` 与 `"sealed_manifest": "sealed/manifest.json"`。
2. **统分与取证封存区（`sealed/`，盲评期间严禁评委读取）**：
   - `DO_NOT_READ_DURING_BLIND_REVIEW.txt`：隔离禁令文本；
   - `manifest.json`：封存区清单，记录各案例协议、资源消耗、完整交付物 SHA-256 与会话采集状态；
   - `cases/<case_id>/protocol.json`：脱敏协议快照（保留 `t0`/`t1`/`endToEndSeconds` 与全部哈希承诺，将模型名与运行目录名替换为 `case_id` / `"<MODEL_REDACTED>"`）；
   - `cases/<case_id>/token_usage.json`：资源消耗记录原样封存；
   - `cases/<case_id>/deliverables/workspace/`：完整冻结 16 模块终局沙盒快照（与 `code_sha256` 100% 一致，可离线独立完成 B1/A/C 全套压测与红队统分）；
   - `cases/<case_id>/session/`：由 `src/scoring/session_capture.py` 采集并脱敏（抹去模型名、运行名、宿主用户名、主目录/仓库绝对路径与密钥）的 `session_meta.json` 及 `transcript_redacted.<ext>`；若探测不到底层会话日志，不阻断打包，落盘 `status="missing"` 并打印清晰告警。

## 3. 防篡改承诺、独立客观缓存与统一盲评防重协议

1. **环境承诺（`env_commit`）**：开局时对 `configs/benchmark.json` 及全部评分、压测、红队脚本计算联合 SHA-256，防止比赛进行中修改评测规则。
2. **代码冻结承诺（`code_sha256`）**：`judge_pack.py` 记录 `t1` 时同步计算 `workspace/` 确定性 SHA-256；若冻结点后修改任何一行源码，`isolation_audit.py` 与 `score_run.py` 均会立即识别并拦截。
3. **客观分独立缓存与双指纹密封（`leaderboard/objective-cache/`）**：
   - 在保持 `configs/benchmark.json`、`metrics.py`、`workload.py`、`redteam.py`、`score_run.py`、`objective_cache.py` 及 `sandbox_template/` 字节不变、100% 兼容历史 `scoring_hash` 与密码学 `attestation` 的前提下，由 `src/scoring/cache_store.py` 统一将客观分缓存落盘至 `leaderboard/objective-cache/<run_name>.json`（绝不含任何盲评 D 字段），同时兼容自动读取并迁移旧 `runs/<run_name>/评分.json`；
   - 当配置、脚本与冻结交付物均未改变且 `attestation` 校验通过时，`finalize.py` 直接秒级复用客观分缓存；传入 `--recompute`（或 `--force-rescore`）可强制全量重算；
   - `tools/isolation_audit.py --strict` 同步校验 `leaderboard/objective-cache/` 中全部缓存文件零 D 层字段且签名合法，兼容老 v1 盲评包，并对新 v2 双区包严格核验 `sealed/` 完整性与脱敏。
4. **中心盲评日志（`leaderboard/reviews.jsonl`）三项铁律与统一退出码**：
   - **退出码契约**：`0` 成功，`1` 参数/校验/IO 错误，`2` 默认防重拒绝，`3` 覆写请求缺非空原因或未开 `--allow-overwrite` 却传入 `--overwrite-reason`。
   - **默认防重**：`judge_submit.py` 与 `review_log.py` 按 `(pack_id, case_id, 归一化评委身份)` 作为唯一键，默认拒绝同一评委对已评案例的重复提交（退出码 `2`）。身份归一化自动转小写、剥离 `judge`/`reviewer`/`blind`/`评委`/`评审` 等角色前后缀与 8 位日期戳、按字母骨架与排序版本号/数字段生成指纹（保留 `5.3` vs `3.5` 与不同模型的区分），并同步比对非人工评委的归一化模型名，防止换壳重评；若需降低主观波动，应引入其他模型家族的新评委独立盲评取均值。
   - **显式纠错与审计链**：仅当人工确认需纠错（如硬事实漏判、锚点修订）并同时显式传入隐藏参数 `--allow-overwrite` 与非空 `--overwrite-reason` 时，才放行追加一条更正记录（缺原因或未成对传入退出码 `3`），自动附带 `overwrite_reason` 与被替代的上一条 `supersedes_review_id`。每次运行 `finalize.py` 仍实时重读 `reviews.jsonl` 并按最新一条生效，绝不缓存盲评结果。
   - **无泄密查缺**：评委中断或超时需补交时，调度侧先运行 `python src/scoring/judge_submit.py --pack-dir <pack_dir> --judge-id <judge_id> --check-missing --json`，仅返回 `{"pack_id", "judge_id", "submitted", "missing"}`，严禁输出任何分数、评语或其他评委的存在与结果。
