# 信任域隔离、双区匿名包与计时协议（`docs/protocol.md` · 选手禁读）

1. **选手域**：仅允许读 `AGENTS.md §0–§1` 与自身沙盒 `runs/<model>/workspace/`、`runs/<model>/token_usage.json`；严禁访问 `src/`、`configs/`、`docs/`、`leaderboard/` 及他人沙盒。选手填妥 `token_usage.json`、清空 `draft/` 并执行 `python src/scoring/judge_pack.py --model <model>` 后即收工，严禁运行任何审计、评分或出榜脚本。
2. **两阶段冻结与标准资源消耗文件**：
   - `tools/start_run.py` 打下起点 `t0`、锁定 `env_commit`，并生成标准 `runs/<model>/token_usage.json` 模板（含 `schema_version`、`input_tokens`、`output_tokens`、`total_tokens`、`cache_read_tokens`、`cache_write_tokens`、`source`、`note`）；
   - `tools/next_stage.py` 冻结 `snapshots/stage1/` SHA-256 并投放 Stage 2 与全新 `prod_incident.db`；
   - `src/scoring/judge_pack.py` 打包前强校验 `draft/` 为空、无预生成评分文件且 `token_usage.json` 合法，冻结终点 `t1` 与终局 `code_sha256`（含 `prod_incident.db` 逻辑表内容哈希），生成 `xiaonuo-pack-v2` 双区匿名包。
3. **双区匿名包结构（`xiaonuo-pack-v2`）与底层会话采集**：
   - **盲评可读区**（`README.md`、`OFFICIAL_LEVEL5_BASELINE.md`、`RUBRIC.md`、`SUBMIT.md`、`pack.json`、`case-XX/`）：严禁含模型真名、客观分或墙钟耗时；`README.md` 首行醒目声明盲评期间严禁读取 `sealed/`；
   - **统分与取证封存区（`sealed/`）**：含 `DO_NOT_READ_DURING_BLIND_REVIEW.txt`、`manifest.json`（含 `deliverables_sha256`）及各案例 `cases/<case_id>/` 下的脱敏 `protocol.json`（模型名替换为 `<MODEL_REDACTED>`、运行名替换为 `case_id`）、`token_usage.json`、`deliverables/`（`snapshots/stage1/` 与 `workspace/` 含修复后的 `prod_forensics/prod_incident.db`）以及 `session/session_meta.json` + 脱敏会话日志 `transcript_redacted.<ext>`；
   - **底层会话采集（`src/scoring/session_capture.py`）**：按 `--session-log` 显式路径 > 环境变量 > 宿主目录时间窗+关键词自动匹配顺序采集，落盘前自动脱敏模型名、运行名、宿主用户名、主目录/仓库路径与常见密钥；探测不到时不中断打包，落盘 `status="missing"` 并输出明确告警（自动化测试可用 `--no-auto-session` 关闭自动扫描）。
4. **客观分独立缓存与离线凭包统分**：
   - 客观分 80 分仅在汇总出榜阶段由 `score_run.py` / `finalize.py` 计算，双指纹防篡改缓存统一存放于 `leaderboard/objective-cache/`（严禁含 D 层字段）；
   - `finalize.py` 统一支持 `--model`、`--pack-dir`、`--d-aggregate {mean,median}`、`--min-judges`、`--allow-partial`、`--dry-run`、`--recompute`（别名 `--force-rescore`）、`--objective-cache-dir`（别名 `--cache-dir`）与 `--review-log`；当脱离 `runs/` 或显式传入 `--pack-dir` 时，自动从 `sealed/cases/<case_id>/` 还原临时运行目录完成客观压测并写入 `leaderboard/objective-cache/`；
   - 盲评分 20 分仅由独立评委审阅匿名包可读区后通过 `judge_submit.py` 追加至 `leaderboard/reviews.jsonl`，绝不缓存。
5. **盲评防重、显式人工纠错与无泄密查缺**：
   - **统一退出码**：`0`（成功）、`1`（参数/校验/IO 错误）、`2`（同评委同案例重复提交默认拒绝）、`3`（`--allow-overwrite` 缺少非空 `--overwrite-reason`，或未开 `--allow-overwrite` 却传入 `--overwrite-reason`）；
   - **默认一案一评防重与宽容身份归一化**：`review_log.append_review`、`check_missing_cases`、`dedupe_latest` 与 `judge_submit.py` 按 `(pack_id, case_id)` + 归一化评委身份执行防重、查缺与去重。归一化规则为转小写、剥离常见角色前后缀（`judge`/`reviewer`/`blind`/`评委`/`评审` 等）与 8 位日期戳、去分隔符后提取字母骨架与排序后的版本号/数字段（保留 `5.3` 等点分版本号整体性以区分 `3.5`），且同步比对非人工评委的归一化模型名，命中任一即视为同一评委（人工评委 `human` 仅按评委标识区分）；
   - **维护侧显式纠错与完整审计链**：`leaderboard/reviews.jsonl` 坚持只追加不改写历史行，`finalize.py` 实时读取并按同评委最新一条生效。仅当维护/汇总侧人工确认需要纠错并同时传入隐藏参数 `--allow-overwrite` 与非空 `--overwrite-reason` 时才放行追加，新记录自动写入 `overwrite_reason` 与被替代的上一条 `supersedes_review_id`；该开关不对普通评委暴露；
   - **无泄密只读查缺**：`judge_submit.py --pack-dir <pack> --judge-id <id> --check-missing --json` 输出紧凑 JSON `{"pack_id", "judge_id", "submitted", "missing"}`，严禁输出任何分数、评语或其他评委的存在与结果。
6. **隔离与计时审计**：
   - 统一使用 `python tools/isolation_audit.py --strict`（区分盲评可读区与 `sealed/` 封存区审计，兼容历史 v1 包，严格校验 v2 包封存区完整性、脱敏与 `leaderboard/objective-cache/` 合规签名）和 `python tools/timing_audit.py runs --strict`。
