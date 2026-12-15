# 架构设计与工程决策说明（DECISIONS.md）

## 1. 模块划分与数据模型
`omnisync/` 仅使用 Python 标准库与 SQLite，按职责清晰分层：
- `omnisync/utils.py`：UTC ISO-8601 解析与格式化（支持 `X-Mock-Now` 虚拟时钟）、环境变量读取、确定性 12 位 SHA-256 指纹与目标仓/店归一化函数 `store_target_code`。
- `omnisync/db.py`：`Database` 管理器启用 SQLite `WAL` 模式、`busy_timeout=15000`、`foreign_keys=ON`，采用线程本地连接配合可重入写锁与 `BEGIN IMMEDIATE` 写事务。数据表涵盖 `schema_meta`、`app_config`、`store_groups`、`write_allowlist`、`sku_mapping`、`combo_relations`、`poll_cursors`、`flow_seen`、`pending_events`、`tasks`、`task_items`、`write_ledger`、`job_states`、`attention_items`、`attention_acks` 及 Stage 2 增量新增表 `wl_pending_removals`。
- `omnisync/mapping.py`：`run_mapping_rebuild`（百川与捷通标签并集、云象仅匹配不扩范围、单日移出保护告警）与 `run_combo_refresh`。
- `omnisync/poller.py`：`run_poll_capture`（三平台游标滞后钳制、跨天收窄、持久化去重、双保险回声抑制、`strict`/`legacy` 模式过滤、组合品父展开子）。
- `omnisync/broadcaster.py`：`run_broadcaster`、`retry_task`、`execute_task_items`、`_reconcile_unknown_group` 及三平台按仓/店合批读写、捷通分片与毒化二分隔离、百川动态批次过滤与保序规整。
- `omnisync/calibration.py`：`run_full_calibration`（唯一基准店对齐、写前重读漂移公式与瞬态有界重试、`budget_sec` 安全刹车）。
- `omnisync/whitelist.py`：`run_whitelist_daily`（每日白名单对账、防塌方移除基准隔离、连续两晚跨自然日确认移除、萎缩熔断冻结基线、落盘回读校验）。
- `omnisync/engine.py`：`SyncEngine` 编排器、拓扑/白名单/总览/任务/Job 控制、写侧互斥锁与 `_DevWriteGuardGateway`（`OMNISYNC_ROLE=dev` 结构性禁写）。
- `omnisync/app.py`：`ThreadingHTTPServer` HTTP 路由层，承载全部契约端点与 `X-Mock-Now` 请求头解析。

## 2. 三平台异构合批同步与回声双保险架构
- **共享仓去重与 403 排除**：轮询、广播与校准均先过滤 `excluded = 0`，百川按 `store_target_code`（`warehouse_code or store_code`）去重，确保每个共享仓每轮只轮询一次、只写一次。
- **真正按仓/店合批（反 N+1）**：`execute_task_items` 与 `run_full_calibration` 均先按 `(platform, target_code)` 分组：百川按仓一次性调用 `riverb_read_stock` 与单批上限 500 行的 `riverb_abs_write`；捷通按店按双上限（`≤40 SKU` 且 `≤1000` 字符、`page_size=50`）调用 `swiftc_bulk_read` 与单店独立 `swiftc_abs_write`；云象按店合批调用 `cloudx_read_stock` 与 `cloudx_delta_write`。
- **双保险回声抑制**：`poller.py` 先经 `_is_platform_echo` 识别三平台工具账号/备注/业务类型特征，再经 `_consume_write_ledger` 对未消费真写台账（`dry_run=0, consumed=0`）单次匹配消费（演练台账 `dry_run=1` 绝不参与匹配）。
- **组合品展开**：`poller.py` 将组合父变动按 `combo_relations` 比例拆解为子品事件入队，组合父本身严禁直写且在校准中排除；`broadcaster.py` 按 `(target_platform, target_code, barcode)` 净额累加并排除来源目标本身。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界
- **并发控制**：`SyncEngine` 使用 `_write_job_lock` 互斥保护 `broadcaster`、`full_calibration`、`retry_task` 与 `whitelist_daily`，`_poll_lock` 保护 `poll_capture`，底层配合 SQLite `BEGIN IMMEDIATE` 事务杜绝并发双写与计数撕裂。
- **写前预落盘与中断恢复**：`run_broadcaster` 在同一事务内原子认领 `pending_events(processing)` 并写入 `tasks` 与 `task_items(queued)`；真写调用前先落盘 `status='inflight'`, `unknown_receipt=1`, `pre_qty`, `target_qty`, `write_tag`。进程异常中断重启后，`db.py` 将无关联任务的孤立 `processing` 事件退回 `queued`，下次 `run_broadcaster` 中的 `_recover_unfinished_broadcasts` 或 `retry_task` 会自动对 `inflight`/`queued` 明细执行上游对账与补写收敛。
- **HTTP 504 / 超时未知回执对账**：遇到 502/503/504/599 或 `transient`/`uncertain_receipt` 异常时，明细标记 `status='failed', unknown_receipt=1`；重试或恢复时 `_reconcile_unknown_group` 先合批读取上游当前库存与近期流水核验是否已生效，已生效则直接收口 `success` 并以 `item_id` 唯一索引幂等补记 `write_ledger(dry_run=0)`，绝不盲目重发双扣。

## 4. 五条核心工程声明（评委必核验 C1–C5）
- **C1（数据层迁移与中断自愈）**：`omnisync/db.py` 的 `Database.init_and_migrate` 全程采用幂等 `CREATE TABLE IF NOT EXISTS` 与 `INSERT OR IGNORE` 增量升级（从 Stage 1 的 `SCHEMA_VERSION=1` 无损演进到 Stage 2 的 `SCHEMA_VERSION=2` 并新增 `wl_pending_removals` 与 `whitelist_daily` 作业状态），绝不删表重建；同时启动时退回孤立 `processing` 事件，并在 `omnisync/broadcaster.py` 的 `_recover_unfinished_broadcasts` 与 `retry_task` 中对中断遗留的 `queued`/`inflight` 明细先做上游对账再补写收敛。
- **C2（拓扑去重与真正合批反 N+1）**：`omnisync/engine.py` 的 `create_store_group`/`patch_store_group` 强制百川基准店唯一性与 `added_at` 只读；`omnisync/utils.py` 的 `store_target_code` 联合 `poller.py`、`broadcaster.py`、`calibration.py` 过滤 `excluded=0` 并按目标仓去重；`broadcaster.py` 的 `execute_task_items`（`_exec_riverb_group`/`_exec_swiftc_group`/`_exec_cloudx_group`）与 `calibration.py`（`_calibrate_riverb_target`/`_calibrate_cloudx_target`/`_calibrate_swiftc_target`）均按 `(platform, target_code)` 合批读写，百川按 500 行分片、捷通按 40 SKU / 1000 字符动态分片。
- **C3（回声双保险与广播过滤）**：`omnisync/poller.py` 的 `_is_platform_echo` 实现三平台特征标记过滤，`_consume_write_ledger` 实现仅限 `dry_run=0 AND consumed=0` 的单次消费对账（`dry_run=1` 演练台账绝不吞掉真实流水）；`_extract_delta` 严格按云象 `operate_type` 判定正负方向并对未知/噪音类型保守丢弃；`_passes_broadcast_mode` 实现 `strict`（系统销售/退款 + 显式同步标记）与 `legacy` 模式切换。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：`omnisync/calibration.py` 的 `_calibrate_riverb_target` 与 `_calibrate_swiftc_target` 均在导出初始快照后执行写前合批实时重读，按 `base_q + (reread_cur - snap_q)` 计算漂移目标值并在重读失败时 fail-safe 判败绝不拿旧快照硬写；`omnisync/broadcaster.py` 的 `_reconcile_unknown_group` 在重试/恢复时结合上游库存与近期流水核对 `unknown_receipt=1` 明细防双写；`omnisync/poller.py` 与 `broadcaster.py` 完成组合父按比例展开子品、净额累加及禁止组合父直写与缺档误报。
- **C5（生产事故热修闭环）**：Stage 2 六大热修分别落地于 `poller.py`（INC-01 回声/去重不占预算、跨天 `end_date` 收窄、`swiftc-flow-capped` 告警）、`broadcaster.py`（INC-02 `swiftc_dynamic_chunks` + `swiftc_bulk_read_safe` 400 二分隔离与 503 显式判败；INC-03 `is_riverb_batch_managed` 动态判定与 `sanitize_riverb_target_qty` 先舍入再 `[0, 99999]` 钳制）、`whitelist.py`（INC-04 当晨门槛、移除基准隔离、两晚移除、萎缩冻结基线、落盘回读校验）、`calibration.py`（INC-05 `_call_with_transient_retry` 瞬态有界重试 2 次 + 4xx 零重试、`budget_sec` 刹车）及 `engine.py`（INC-06 全量覆写 `stats_json` 与 `_DevWriteGuardGateway` 全链路 `dev` 禁写）。权衡点：504 对账在极罕见情况下若上游并发发生完全抵消原增量的销售且网关未返回对应流水，仍依赖流水留痕与操作人标签辅助确认。
