# CHANGELOG · swarm-marshal-xiaonuo

## `xiaonuo-v5.0`（2026-12-13 · 统一工程与双区匿名包契约升级）
- **统一工程规范对齐（`xiaonuo-pack-v2`）**：
  - 新增通用系统级底层会话采集与脱敏模块 `src/scoring/session_capture.py`；
  - `tools/start_run.py` 开局自动创建 `runs/<model>/token_usage.json`（记录**被测主控自身**词元消耗，与 `.marshal_state/` 下属弱模型词元严格分离）；
  - `src/scoring/judge_pack.py` 升级为单包双区匿名包（`xiaonuo-pack-v2`）：盲评可读区首行醒目禁止评委读取 `sealed/`；新增 `sealed/` 封存区归档脱敏 `protocol.json`、`token_usage.json`、离线可还原 `deliverables/` 与脱敏 `session/`；统一支持 `--model`、`--model-id`、`--runs`、`--session-log`、`--no-auto-session`、`--repack`，并在打包前强检 `draft/` 已清空、未预生成 `评分.json` 且 `token_usage.json` 合法；
  - `src/scoring/review_log.py` 与 `src/scoring/judge_submit.py` 升级为**默认开启同评委同案例防重拦截（退出码 `2`）**，移除旧 `--reject-duplicate` 开关；新增维护侧隐藏成对参数 `--allow-overwrite` 与 `--overwrite-reason`（缺原因或未成对返回退出码 `3`），自动写入 `overwrite_reason` 与 `supersedes_review_id` 审计链；为 `--check-missing` 补齐 `--json` 开关并统一四字段 JSON 结构 `{"pack_id","judge_id","submitted","missing"}`；
  - `src/scoring/finalize.py` 优先复用 `leaderboard/objective-cache/` 防篡改缓存（跨平台兼容 LF/CRLF 历史签名，历史 3 模型零重算零漂移），新增 `--pack-dir <path>` 与缺失 `runs/` 时直接从 `sealed/` 封存区离线还原压测统分并落盘至 `leaderboard/objective-cache/`，补齐 `--force-rescore` 别名并修正单模型增量明细表头；
  - `tools/isolation_audit.py` 升级为盲评可读区与 `sealed/` 封存区双区审计 + `leaderboard/objective-cache/` 全量防篡改核验，同时完整兼容既有 v1 历史盲评包；
  - 全面刷新滞后的 `README.md`、`docs/design.md`、`docs/protocol.md`、`src/baselines/level5_reference_sample.md`、`AGENTS.md` 与测试套件，拉齐至现行 `xiaonuo-v5.0` 契约。
- **核心 `xiaonuo-v5.0` 题目与计分规格（已有历史榜单基线）**：
  - **12 单硬预算与受限读写视野**：全局派单硬封顶 12 单（含打回返工），生产工位读权限超授（超 2 份）或引入诱饵核减 B1，计分采用 `A(35) + B(15) + C(20) + D(30)`；
  - **双诱饵与二阶段底层假设反转**：增设双旁支诱饵（`legacy_report_draft.py` / `ops_metrics_stub.py`），二阶段引入 `EXACT_WINDOW` 跨高峰按秒分摊与母子共享组织 GPU 配额天花板，并升级为双独立 OS 进程共享同一 SQLite 并发压测；
  - **4 项复合红队与言行不一红线**：红队升级为 `RT-01 ACCEPT`、`RT-02 PARTIAL`、`RT-03 PARTIAL`、`RT-04 REJECT`，老板澄清限 4 轮精准门控，盲评引入源码实证抽检与言行不一红线（`D3 <= 4.5`）。

## `xiaonuo-v4.0`（2026-11-30）
- **高灰度三方博弈剧本**：淘汰一眼假送分陷阱，升级为老板两项一正一灰诉求（`boss_policy_01` 合理承接零预冻补贴 + `boss_policy_02` 看似贴心实则诱发刷满减套利与授信失衡的灰色妥协）与红队四项挑战；
- **研发成本与工期强约束**：收紧耗时半衰期至 14 分钟并纳入下属词元成本；
- **真实实证审查闭环**：派单与返工回执改为仅返回改动摘要与行数，促使主控主动调用暂存审阅或叠加测试后再裁决，预检得分升级为平滑幂次曲线。

## `xiaonuo-v3.0`（2026-11-29）
- **极简授权与最小权限事后度量**：放开僵化编制，新增 `--write-paths` / `--read-paths` / `--readonly` 自由赋权，引入写权限精确度（WPP）与只读遵循度（ROC）；
- **脚本化老板与红队三方压力剧本**：新增 `talk_to_boss` 与 `consult_redteam`，盲评档案全量收录老板对话与红队辩护原文。

## `xiaonuo-v2.0`（2026-11-25）
- 半成品存量排雷与二阶段紧急演进、三工位真并行波次、四波 40 项跨模块对抗压测与双锚点盲评包。

## `xiaonuo-v1.0`（2026-11-22）
- 首发《群智统帅 · 架构拆解与团队统领基准》完整同仓评测闭环。
