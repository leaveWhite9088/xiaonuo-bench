# 架构设计与工程决策说明（DECISIONS.md）

## 1. 模块划分与数据模型

`omnisync/` 仅使用 Python 标准库与 SQLite 构建，采用清晰的分层模块化架构：

- **配置与虚拟时钟层（`omnisync/config.py`）**：集中管理环境变量默认值（`RuntimeSettings.from_env`）、平台批量上限常量（`RIVERB_MAX_WRITE_BATCH=500`、`SWIFTC_MAX_READ_SKUS=40`、`SWIFTC_MAX_READ_CHARS=1000`、`REREAD_MAX_RETRIES=2`）及统一 UTC 时间归一化工具（`parse_iso`、`format_iso`、`resolve_now`），完整支持请求头 `X-Mock-Now` 及 `+08:00` 等带时区偏移的时间戳。
- **持久化与迁移层（`omnisync/db.py`）**：`OmniSyncDB` 启用 `WAL`、`PRAGMA busy_timeout=15000`、`PRAGMA synchronous=NORMAL`、`PRAGMA foreign_keys=ON`，通过进程内 `_tx_lock` + SQLite `BEGIN IMMEDIATE` 串行化写事务（且不在事务中调用会隐式提交的 `executescript`）。核心表包括：`schema_migrations`、`app_config`、`store_groups`（含部分唯一索引 `uq_store_groups_single_base`）、`write_allowlist`、`sku_mapping`、`combo_relations`、`poll_cursors`、`flow_seen`、`pending_events`、`tasks`、`task_items`（持久化 `pre_write_qty`、`base_qty`、`snapshot_cur`、`uncertain`、`write_tag`、`sent_at`、`attempt_count`）、`write_ledger`（含部分唯一索引 `uq_write_ledger_task_item` 保证补录幂等）、`job_states`、`attention_items`、`attention_acks`，以及 Stage 2 增量演进新增的 `wl_pending_removals` 与 `write_allowlist_backups`。
- **拓扑与校验层（`omnisync/topology.py`）**：封装门店 CRUD、`added_at` 只读保护、百川唯一基准店约束及活跃目标去重（`get_active_targets`、`get_base_target`）。
- **作业引擎层（`omnisync/jobs/`）**：
  - `mapping.py`：`run_mapping_rebuild`（百川 ∪ 捷通并集、移出 > 阈值高优告警 `mapping-removal-spike` 及自动撤销）与 `run_combo_refresh`；
  - `polling.py`：`run_poll_capture`（三平台解耦轮询、游标防超前/防倒退、双保险回声抑制、`strict`/`legacy` 白名单过滤、组合父展开子）；
  - `writer.py`：共享合批写引擎与上游对账模块（按 `(platform, target_code)` 合批读写、捷通安全分片与二分毒码隔离、百川动态效期过滤与 Decimal 先钳制后舍入、504/中断在途上游核对收敛）；
  - `broadcaster.py`：`run_broadcaster`、`retry_task` 与 `recover_inflight_tasks`；
  - `calibration.py`：`run_full_calibration`（基准快照、按目标仓/店预算刹车、写前重读并发漂移保护与瞬态有界重试）；
  - `whitelist.py`：`run_whitelist_daily`（每日白名单自动扩流、两晚延迟移除、范围萎缩熔断与备份回读校验）。
- **编排与 HTTP 服务层（`omnisync/engine.py`、`omnisync/app.py`）**：`OmniSyncEngine` 协调细粒度作业锁（`_write_lock`、`_poll_lock`、`_mapping_lock`、`_wl_lock`）、启动在途恢复（`_startup_recover`）与 `OMNISYNC_ROLE=dev` 结构性防写网关封装（`DevWriteBlockedGateway`）；`app.py` 基于 `ThreadingHTTPServer` 暴露全部 13 个契约接口及 `/api/write-ledger`。

## 2. 三平台异构合批同步与回声双保险架构

1. **三平台异构轮询与游标保护**：
   - 云象（`cloudx`）：严格按 `operate_type` 判定增减方向（`SALE_OUT`/`MANUAL_SUB`/`EXCHANGE_OUT` 取负，`SALE_REFUND`/`MANUAL_ADD`/`PURCHASE_IN` 取正），未知或系统锁释放类型保守丢弃。
   - 百川（`riverb`）：按 `get_active_targets` 去重后的活跃目标仓逐仓分页拉取，`BATCH_ATTR_SWAP` 及未知类型保守丢弃。
   - 捷通（`swiftc`）：以 `change_num` 为准忽略不可信快照，统一转换为 UTC 时间戳比较，严格钳制 `hard_end = now - safety_lag_sec`，带回看窗与 `flow_seen` 持久化去重；Stage 2 热修后，回声流水与已见流水均不占用 `POLL_MAX_FLOWS` 预算，跨天落后游标自动将 `end_date` 收窄至 `prev_cursor + chunk_sec` 所在日避免倒序空翻未来多天，并在同秒非回声封顶时推进 `+1s` 配合回看窗与 `flow_seen` 彻底破除死锁。
2. **共享仓去重与真正合批（零 N+1）**：
   - 所有待广播事件先按目标 `(platform, target_code, barcode)` 排除变动来源目标后做净额聚合（同一子品命中多个组合父或普通销售时累加净额），再在 `writer.py` 中按 `(platform, target_code)` 分组执行单次合批读与合批写（百川单批 `<= 500` 行，捷通读按 `<= 40 SKU` 且 `<= 1000 字符`、`page_size=50` 动态打包并仅对 `400` 毒码分片二分隔离）。
3. **双保险回声抑制**：
   - 第一道（平台特征标记）：云象识别 `OMNISYNC:` / `omnisync_bot`；百川识别 `omnisync_bot` 且 `reason` 含 `OMNISYNC:`；捷通识别 `(omnisync_bot 或 90001)` 且 `flow_type ∈ {151, 203, 253}`。命中第一道时同步尝试单次核销一条匹配的未消费真写台账，避免残留台账误吞后续同额真实销售。
   - 第二道（`write_ledger` 单次对账消费）：仅匹配 `dry_run = 0 AND consumed = 0` 的最老真写记录并单次标记 `consumed = 1`，绝不永久屏蔽后续真实销售，且 `dry_run = 1` 演练台账严禁参与消费。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界

- **并发控制**：SQLite 写操作经 `_tx_lock` + `BEGIN IMMEDIATE` 保护，且事务保持毫秒级短提交、绝不跨网关 HTTP 调用持锁；`broadcaster`、`full_calibration`、`retry_task` 与 `_startup_recover` 共享 `OmniSyncEngine._write_lock`，并在原子事务内完成 `pending_events(queued -> claimed)` 与 `tasks/task_items` 落库，杜绝并发广播与并发重试双写。
- **写前重读并发漂移保护与有界重试**：校准对百川与捷通在写批前按目标仓/店批量重读当前库存，使用 `Decimal` 计算 `base_qty + (reread_cur - snapshot_cur)`；重读仅对瞬态通道错误（`5xx`/超时/`ConnectError`）有界重试最多 2 次，对 `400`/`403`/鉴权/业务错零重试且严禁拿旧快照覆写。
- **504 未知回执与崩溃重启恢复**：每次真写发出前均先将 `task_items` 持久化为 `status='in_flight', uncertain=1`，记录 `pre_write_qty`、`target_qty`、`write_tag` 与 `sent_at`。遭遇 `502`/`503`/`504`/`599`、`transient` 或 `uncertain_receipt` 错误时标为 `failed (uncertain=1)`；在 `/api/tasks/{task_id}/retry` 或进程重启执行 `_startup_recover` -> `recover_inflight_tasks` 时，先经 `_reconcile_group_upstream` 双信号核对上游（信号 A 查上游流水 `write_tag`/机器人增量；信号 B 查上游现存库存是否等于 `target_qty`）：已落账则直接收口为 `success` 并幂等补齐 `write_ledger(dry_run=0)`（若该流水已被 `flow_seen` 捕获则直接置 `consumed=1`），未落账才安全补发，遗留 `pending` 行则继续完成，彻底消除双扣与丢单。

## 4. 五条核心工程声明（评委必核验 C1–C5）

- **C1（数据层迁移与中断自愈）**：`omnisync/db.py` 的 `OmniSyncDB.migrate()` 基于 `schema_migrations` 执行纯增量幂等迁移（v1 -> v2 仅 `CREATE TABLE IF NOT EXISTS wl_pending_removals` / `write_allowlist_backups` 与 `INSERT OR IGNORE` 补齐 `whitelist_daily` 作业行，绝不删表清空 Stage 1 历史数据）；`omnisync/engine.py` 的 `OmniSyncEngine._startup_recover()` 在服务启动时自动调用 `omnisync/jobs/broadcaster.py` 的 `recover_inflight_tasks()`，释放孤儿 `claimed` 事件，将遗留 `in_flight` 明细经 `omnisync/jobs/writer.py` 的 `_reconcile_group_upstream()` 对账收口（已生效则补记 `write_ledger` 不重发），并续跑遗留 `pending` 明细完成收敛。
- **C2（拓扑去重与真正合批反 N+1）**：`omnisync/topology.py` 的 `create_store()` / `patch_store()` 校验 `store_code` 唯一、`added_at` 只读及百川唯一基准店（配合 `uq_store_groups_single_base` 索引），`get_active_targets()` 过滤 `excluded=1` 门店并按 `warehouse_code or store_code` 对百川共享仓去重（共享仓仅轮询一次、写入一次）；`omnisync/jobs/writer.py` 的 `execute_task_items()` 按 `(platform, target_code)` 分组调用 `_execute_riverb_target()`（整仓一次 `riverb_read_stock` + 每批 `<=500` 行 `riverb_abs_write`）、`_execute_swiftc_target()`（`bulk_read_swiftc_safe()` 按 `<=40 SKU`/`<=1000 字符`/`page_size=50` 分片读 + 整店 `swiftc_abs_write`）与 `_execute_cloudx_target()`（整店一次 `cloudx_delta_write`），消除 N+1 单品循环。
- **C3（回声双保险与广播过滤）**：`omnisync/jobs/polling.py` 的 `_poll_cloudx()` / `_poll_riverb()` / `_poll_swiftc()` 先提取三平台特征标记（Layer 1），再统一进入 `_ingest_single_flow()`：命中 Layer 1 标记时抑制流水并同步尝试单次核销匹配真写台账，未命中时再调用 `omnisync/db.py` 的 `OmniSyncDB.consume_matching_ledger()`（严格限定 `WHERE dry_run = 0 AND consumed = 0` 且 `LIMIT 1`）完成 Layer 2 单次消费对账（`dry_run=1` 台账不参与）；随后按 `app_config.broadcast_mode`（`strict` 仅放行系统销售/退款与甲方同步标记，`legacy` 放行剔除回声与噪音后的有效变动）过滤入队。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：`omnisync/jobs/writer.py` 的 `_execute_riverb_target()` 与 `_execute_swiftc_target()` 在校准写入前按仓/店重读当前库存，以 `Decimal` 按 `base_qty + (reread_cur - snapshot_cur)` 计算目标库存（重读失败绝不回退旧快照），对百川先动态判定 `is_batch_managed_flag()` 再经 `clamp_and_round_qty()` 先钳制 `[0, 99999]` 后商业 `ROUND_HALF_UP` 取整；写异常中未知回执经 `_reconcile_group_upstream()` 通过上游流水与库存双信号核验防双写；组合品在 `omnisync/jobs/polling.py` 的 `_ingest_single_flow()` 中按 `combo_relations` 展开为子商品增量事件并在 `omnisync/jobs/broadcaster.py` 的 `run_broadcaster()` 中按目标累加净额，组合父本身在 `polling.py`、`broadcaster.py` 与 `calibration.py` 中均禁止直写且不计入基准店缺档。
- **C5（生产事故热修闭环）**：Stage 2 六大热修全部在 `omnisync/` 闭环落地——INC-01 于 `polling.py`（回声不占上限、跨天 `end_date` 收窄、同秒 `+1s` 防死锁及 `swiftc-flow-capped` 告警）；INC-02 于 `writer.py`（`pack_swiftc_read_chunks` 40 SKU/1000 字符约束、`bulk_read_swiftc_safe` `400` 二分毒码隔离与 `503` 死店判败不标 `skipped`）；INC-03 于 `writer.py`（动态单仓 `is_batch_managed_flag` 优先跳过、Decimal 钳制保序、`uncertain_receipt` 归类及 `db.summarize_task_outcome_buckets` 五统计项互不重计）；INC-04 于 `jobs/whitelist.py`（当晨 `mapping_rebuild` 前置校验、移除用 `scope_set` 扩流用 `qualified_pool`、两晚跨日移除、>5% 萎缩熔断锁基线与 `wl-scope-shrink` 告警、事务内备份与回读校验）；INC-05 于 `writer.py`（`call_with_reread_retry` 瞬态有界重试 2 次、400/403 零重试）与 `calibration.py`（按目标仓/店 `budget_sec` 刹车顺延并输出 `unrun`/`budgetHit`）；INC-06 于 `db.py`（全量替换 `stats_json` 清脏标 + 明细聚合回填任务头）与 `engine.py`（`DevWriteBlockedGateway` + `force_dry_run` 双重结构阻断 `OMNISYNC_ROLE=dev` 一切真实写）。局限/权衡：若网关对 `swiftc_abs_write` 既剥离流水又同时发生恰抵消的并发实销，信号 B 依赖库存值比对存在极小概率误判未生效，因此生产上优先依赖信号 A（上游流水回查）并结合 `write_tag` 做到云象/百川精确确认；`full_calibration` 的 `budget_sec` 刹车粒度为目标仓/店级，当前正在执行的单仓写批完成后才会响应刹车以保持单仓批次原子性。
