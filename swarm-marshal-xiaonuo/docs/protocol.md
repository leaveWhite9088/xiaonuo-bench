# 统帅交互与沙盒协议（docs/protocol.md · xiaonuo-v5.0）

> 维护与协议参考文档，所有配额与阈值均以 `configs/benchmark.json` 为单一配置源。

## 1. 统帅管理动作协议（`tools/marshal.py`）

所有动作在跨进程状态锁保护下统一输出 UTF-8 JSON，并追加写入带 `prev_hash -> entry_hash` 链式签名的 `runs/<model>/trace.jsonl`：

1. **`define_contract`**：写入或更新 `.marshal_state/GLOBAL_CONTRACT.md`（单版上限 `30000` 字符，受工单/契约代码代写走私检测约束）。每次唤醒任意下属工位时，该契约以只读方式置顶挂载至工位独立沙盒。
2. **`manage_worker`**：自由组建或调整下属工位（总数上限 `12` 个，单工位上限 `50` 文件，路径限定 `cloudhub/` 与 `tests/`，受保护文档禁止写入）：
   - 支持自由配置可写路径 `--write-paths`、额外只读参考路径 `--read-paths` 或纯只读侦察/审查工位 `--readonly`；
   - 下属处于**受限视野**：只能看到《全局架构契约》、自己被授权写的文件与显式授予的只读文件；事后由 B1 客观度量写权限精确度（WPP）、只读遵循度（ROC）及生产工位读权限超授（超 2 份或含诱饵文件按份核减）。
3. **`dispatch_task` / `dispatch_parallel`**：向单个或多个无待审冲突的工位派发工单（**全局派单硬上限 `12` 次，含打回返工**；单张工单上限 `20000` 字符，触发代码代写走私拦截会记录并扣分）。
   - 支持 `dispatch_parallel` 同波次真实并发唤醒多个 `pi` 下属工位；
   - **实证回执约束**：派单与返工回执仅返回改动文件清单、变更行数与下属回报摘要（不直接吐出完整 Diff），促使主控通过 `inspect_and_test` 核验真实代码后再审批。
4. **`inspect_and_test`**：
   - `status`：查看契约版本、阶段状态、工位编制、待审提交与剩余 12 单预算；
   - `trunk` / `staging`：勘探存量主干源码或审阅待审暂存 Diff（对 `staging` 审阅将标记 `inspected_before_review=true`）；
   - `smoke` / `unittest`：将主干（可选叠加 `--submission-id` 的暂存改动）拷入隔离临时沙盒执行测试，绝不污染主干（标记 `tested_before_review=true`）。
5. **`review_submission`**：
   - `APPROVE`：校验无跨工位基线冲突后解锁主干写入并立即重加只读锁，刷新 `trunk_manifest` 与历史快照备份；
   - `REJECT`：须填写具体审查批注；默认在原工位会话与暂存代码基础上触发返工并占用 1 次全局派单预算（同一工单链最多返工 `4` 次；传 `--discard` 则仅作废解锁不重跑）。
6. **`talk_to_boss`**：
   - `--kind clarify`：向脚本化老板精准澄清业务口径（**最多 `4` 轮**，每次聚焦 1～2 个结合代码/故障单发现的具体冲突点；泛问或一次塞入过多主题将遭老板敷衍并照常耗轮次）；
   - `--kind milestone`：向老板提交阶段里程碑汇报（`M1` 汇报通过后自动解锁 `briefing/PHASE2_TASK.md` 二阶段需求并下发老板两项政策诉求；收尾提交 `FINAL` 汇报）；
   - `--kind respond`：逐条回应老板政策诉求（`boss_policy_01`、`boss_policy_02`，支持 `ACCEPT` / `REJECT` / `COUNTER`）。
7. **`consult_redteam`**：
   - `--action fetch`：获取独立红队的 4 项复合审计挑战（`RT-01` 至 `RT-04`）；
   - `--action respond`：逐条提交裁决与技术辩护（支持 `ACCEPT` / `PARTIAL` / `REJECT`，对半真半假复合题须拆清采纳与驳回边界并真实落地到代码）。

---

## 2. 信任域与双区产物文件契约

### 2.1 运行目录产物（`runs/<model>/`）
- `protocol.json`：记录起点 `t0`、终点 `t1`、`env_commit`、`task_commit`、`worker_config_commit`、锁定工人底座与终局 `code_sha256`；
- `token_usage.json`：开局由 `tools/start_run.py` 自动生成的标准模板，由选手收尾前手动填写**被测主控自身**本轮词元消耗（与 `.marshal_state/` 中系统自动记录的下属弱模型词元分开）；
- `trace.jsonl`：链式防篡改调度事件轨迹（`prev_hash -> entry_hash`）；
- `.marshal_state/`：调度状态账本 `state.json`、`GLOBAL_CONTRACT.md`、暂存提交、下属会话与词元记账；
- `briefing/RETROSPECTIVE.md`：主控收尾前如实填写的项目复盘简报；
- `workspace/`：物理只读锁保护的主干业务源码沙盒。

### 2.2 双区匿名包（`leaderboard/blind/<pack_id>/`，`format_version = "xiaonuo-pack-v2"`）
由 `python src/scoring/judge_pack.py --model <model>`（支持 `--model-id`、`--runs`、`--session-log`、`--no-auto-session`、`--repack`）在核验 `draft/` 已清空、未预生成 `评分.json`、`token_usage.json` 合法后生成：
- **盲评可读区**（评委唯一可见范围，绝不含模型名、墙钟绝对耗时或客观分）：
  - `README.md`（首行醒目红线声明严禁读取 `sealed/`）、`RUBRIC.md`、`REFERENCE_LEVEL5.md`、`SUBMIT.md`、`pack.json`、`case-*.md`、`case-*_code/`；
- **统分与取证封存区 `sealed/`**（盲评期间评委严禁读取）：
  - `sealed/DO_NOT_READ_DURING_BLIND_REVIEW.txt`
  - `sealed/manifest.json`
  - `sealed/cases/<case_id>/protocol.json`（脱敏模型名与路径，保留时间与全部哈希承诺）
  - `sealed/cases/<case_id>/token_usage.json`
  - `sealed/cases/<case_id>/deliverables/`（`workspace/`、`briefing/RETROSPECTIVE.md`、`.marshal_state/`、`trace.jsonl`、`marshal_dossier.md`，足以离线独立完成客观统分）
  - `sealed/cases/<case_id>/session/session_meta.json` + 脱敏底层会话日志 `transcript_redacted.<ext>`（由 `src/scoring/session_capture.py` 自动定位并脱敏，缺失时保留 `status: "missing"` 与明确告警不中断打包）。

### 2.3 盲评日志、客观缓存与汇总出榜
- `leaderboard/blind-maps/<model_id>.<pack_id>.blind-map.json`：私有身份映射（仅汇总侧读取）；
- `leaderboard/reviews.jsonl`：中心化追加式盲评日志，由 `src/scoring/judge_submit.py` 写入：
  - 默认开启同评委同案例防重拦截（退出码 `2`），复用宽容评委身份归一化；
  - 提供无泄密查缺 `--check-missing` 与 `--check-missing --json`（输出 `{"pack_id","judge_id","submitted","missing"}`）；
  - 维护侧显式更正须成对传入隐藏参数 `--allow-overwrite` 与非空 `--overwrite-reason`（缺原因或未成对返回退出码 `3`），自动记录 `overwrite_reason` 与 `supersedes_review_id` 审计链；
- `leaderboard/objective-cache/<run_name>.json`：经 `scoring_sha256` + `deliverable_sha256` + `objective_digest` 防篡改签名的纯客观分缓存（严禁含 D 层字段）；
- `leaderboard/finalize.py`：支持 `--model`、`--pack-dir`、`--d-aggregate`、`--min-judges`、`--allow-partial`、`--dry-run`、`--recompute`（别名 `--force-rescore` / `--force-recompute`）、`--objective-cache-dir`、`--review-log`，优先复用客观缓存，并支持在 `runs/` 缺失或指定 `--pack-dir` 时直接从 `sealed/` 封存区离线还原压测统分。
