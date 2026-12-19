# 架构设计与工程决策说明（DECISIONS.md）

## 1. 模块划分与数据模型
`omnisync/` 仅使用 Python 标准库与 SQLite，按职责分层为以下模块：
- `omnisync/config.py`：运行时环境变量配置（`Settings.from_env()`）、UTC ISO-8601 时间归一化（支持 `X-Mock-Now` 与 `+08:00` 偏移转换）、平台业务类型字典、回声与人工同步标记常量、`is_batch_flag()`、`parse_decimal()`、`clamp_and_round_qty()` 与 `is_already_exists_error()`。
- `omnisync/db.py`：单连接加 `RLock` 保护的 `Database` 封装（WAL + `synchronous=FULL` + `busy_timeout=10000` + `isolation_level=None` 手动 `BEGIN IMMEDIATE` 事务），避免 `ThreadingHTTPServer` 线程本地连接泄漏。核心表涵盖 `meta`、`runtime_config`、`store_groups`（附 `is_base=1` 部分唯一索引）、`write_allowlist`、`sku_mapping`、`combo_relations`、`jobs`、`attention_acks`、`poll_cursors`、`flow_seen`、`sync_events`（`UNIQUE(platform, flow_id, barcode)`）、`tasks`、`task_items`、`write_ledger`（附 `intent_id` 唯一索引防对账重复记账）、`write_intents` 与 `mapping_history`。
- `omnisync/topology.py`：门店拓扑解析与共享仓去重（`store_target_code()`、`load_active_targets()`、`find_active_base_store()`），排除 `excluded=1` 门店并使百川多店共用 `warehouse_code` 仅生成唯一读写目标。
- `omnisync/dev_guard.py`：`DevReadOnlyGatewayClient` 在 `OMNISYNC_ROLE=dev` 下对 `cloudx_delta_write` / `riverb_abs_write` / `swiftc_abs_write` 及任何 `*_write` 动作直接抛出 HTTP 403 `DEV_ROLE_WRITE_BLOCKED`，形成网络外发前的物理阻断层。
- `omnisync/jobs/mapping.py`：`mapping_rebuild`（百川标签 ∪ 捷通标签并集、云象仅匹配不扩范围、移出超阈值告警与确定性 `ackRevision`）与 `combo_refresh`（原子更新 `combo_relations` 并标记 `is_combo_parent=1`）。
- `omnisync/jobs/poll.py`：`poll_capture`（三平台游标滞后钳制、捷通分块收窄 `end_date`、回声不占预算、同秒封顶破死锁、三遍回声抑制、严格/历史模式过滤与组合品展开入队）。
- `omnisync/jobs/write_engine.py`：合批读（含捷通双约束分片与毒片二分隔离、只读瞬态有界重试）、`write_intents` 先写意图日志、按仓/店合批写（百川单批 `<=500`）与 `reconcile_unknown_intents()` 批量上游核对。
- `omnisync/jobs/broadcaster.py`：`broadcaster`（自动收敛崩溃遗留明细、净额聚合、排除来源目标、按 `(platform, dry_run)` 拆任务头防状态混淆）与 `retry_task`（原子认领防并发竞态、`unknown` 意图先行核对）。
- `omnisync/jobs/calibration.py`：`full_calibration`（排除组合父与捷通独有品、写前重读 `Decimal` 漂移保护、重读失败安全中止、动态批次品过滤、预算刹车顺延）。
- `omnisync/jobs/whitelist.py`：`whitelist_daily`（当晨 `mapping_rebuild` 前置校验、剔除近 7 自然日真失败作为合格扩流池、基于 `scope_set` 的两晚延迟移除、萎缩熔断保基线、备份与回读校验）。
- `omnisync/jobs/runner.py` / `omnisync/server.py` / `omnisync/app.py`：作业串行锁与总览聚合、全量覆写 `stats_json`、`CONTRACT.md` 全部 HTTP 端点（含 `GET /api/write-ledger`）与启动入口。

在线平滑迁移策略：启动时 `Database.init_and_migrate()` 先执行幂等 `CREATE TABLE IF NOT EXISTS`，再通过 `_apply_column_migrations()` 探测 `PRAGMA table_info` 补齐缺失列、补插 `ALL_JOBS`（含 Stage 2 新增的 `whitelist_daily`）并将 `schema_version` 升至 `2`，绝不删表或清空既有业务数据。

## 2. 三平台异构合批同步与回声双保险架构
- **轮询与游标**：云象依据 `operate_type` 严格判定 `abs(moving_cnt)` 增减方向；百川按去重后的活跃目标仓逐仓分页；捷通按 UTC `datetime` 归一化比较（兼容 `+08:00` 偏移），`scan_floor = cursor - lookback_sec`、`chunk_end = min(cursor + chunk_sec, hard_end)`、`end_date = fmt_date(chunk_end)`，游标严禁超过 `hard_end = now - safety_lag_sec` 也不得倒退。
- **共享仓去重与反 N+1**：`load_active_targets()` 对百川以 `warehouse_code or store_code` 去重，对 `excluded=1` 门店彻底摘除；广播与校准先按 `(platform, target_code)` 聚合全部待处理商品，再发起仓/店级批量读（百川 `<=500`、捷通 `<=40` SKU 且逗号拼接 `<=1000` 字符且 `page_size<=50`）与批量写（百川 `<=500`）。
- **双保险回声抑制**：先按 `(flow_ts, flow_id)` 升序排列流水以修正捷通倒序翻页；第一遍拦截平台特征回声（云象 `omnisync_bot` 或 `OMNISYNC:`；百川 `omnisync_bot` 且含 `OMNISYNC`；捷通 `omnisync_bot`/`90001` 且 `flow_type in (151,203,253)`）并同步消费匹配的真写台账以防残留误吞真销售；第二遍用未消费真写台账（`dry_run=0 AND consumed=0`）单次消费非系统销售类剥离回声；第三遍防御极少数伪造类型剥离回声（同周时钟下避开真写前的早先真实销售）。`dry_run=1` 台账永不参与回声消费。
- **组合品展开**：`poll_capture` 按 `combo_relations` 将父商品增量拆解为子商品增量（`delta * ratio`），`broadcaster` 按 `(dest_platform, dest_target_code, barcode)` 净额累加，组合父在广播与校准中均被显式排除直写与缺档误报。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界
- **并发事务控制**：SQLite 层由 `Database._lock` + `BEGIN IMMEDIATE` 保护，HTTP 网关调用均置于 DB 锁之外防止长耗时阻塞健康检查与只读查询；`Engine` 为映射、轮询、写侧（广播/校准/重试）与白名单配置独立互斥锁，`broadcaster` 对 `sync_events`、`retry_task` 对 `task_items` 均在事务内先原子改态认领再发起外网调用。
- **写前重读漂移保护**：`full_calibration` 对百川与捷通在写入前执行实时批量重读，使用 `Decimal` 计算 `base_qty + (reread_qty - snapshot_qty)` 并经 `clamp_and_round_qty()` 先钳制 `[0, 99999]` 再商业四舍五入；重读失败时安全判败中止，绝不使用旧快照硬写。
- **504/超时未知回执幂等与崩溃自愈**：真实写请求发出前，事务内先持久化 `write_intents(state='sent')` 并记录 `pre_qty`、`expected_target_qty` 与批次唯一 `reason`（含 `OMNISYNC:`）。若发生 HTTP 5xx/504/超时/断连或进程崩溃重启，启动 `_recover_interrupted_state()` 将在途 `sent`/`in_flight` 意图转为 `unknown`、明细转为 `failed (interrupted_in_flight: unknown_receipt)`、无发送意图明细退回 `queued`、孤儿 `processing` 事件退回 `queued`；随后 `retry_task` 或下次 `broadcaster` 调用 `reconcile_unknown_intents()` 批量核对上游流水（精确 `reason` 或工具账号+时间+增量）与实时库存，已落账者直接收口 `success` 并通过 `INSERT OR IGNORE` 幂等补齐 `write_ledger(dry_run=0)`（若确认流水尚未入 `flow_seen` 则保持 `consumed=0` 供下轮回声抑制），确认未落账者才安全补写，读取仍失败则保持 `unknown` 拒绝盲重发。

## 4. 五条核心工程声明（评委必核验 C1–C5）
- **C1（数据层迁移与中断自愈）**：`omnisync/db.py` 的 `Database.init_and_migrate()`、`Database._apply_column_migrations()` 与 `Database._recover_interrupted_state()` 保证了 Stage 1 老库到 Stage 2（`schema_version=2`、自动补插 `whitelist_daily` 作业）的无损升级，并配合 `omnisync/jobs/broadcaster.py` 的 `_recover_interrupted_items()` 与 `write_intents` 实现崩溃后在途已落账意图幂等收口不重发、未发送事件与明细安全续跑不丢失。
- **C2（拓扑去重与真正合批反 N+1）**：`omnisync/topology.py` 的 `load_active_targets()` 与 `omnisync/server.py` 的 `_handle_create_store()`/`_handle_patch_store()` 实现共享仓只读写一次、`excluded=1` 门店隔离、`is_base=true` 唯一且限百川、`added_at` 只读保护；`omnisync/jobs/broadcaster.py` 的 `_execute_task_items_batch()`、`omnisync/jobs/calibration.py` 的 `run_full_calibration()` 与 `omnisync/jobs/write_engine.py` 的 `execute_batched_write_items()` 按 `(platform, target_code)` 合批读写（百川 `<=500`，捷通读 `<=40` SKU 且 `<=1000` 字符且 `page_size<=50`）。
- **C3（回声双保险与广播过滤）**：`omnisync/jobs/poll.py` 的 `_normalize_*_flow()`、`_consume_matching_ledger()` 与 `_process_platform_flows()` 落地了三平台特征回声剔除（同步消费对应台账）与 `write_ledger(dry_run=0 AND consumed=0)` 单次消费二道防线，以及 `strict`/`legacy` 广播模式白名单判定。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：`omnisync/config.py` 的 `clamp_and_round_qty()` 与 `omnisync/jobs/calibration.py` 的 `run_full_calibration()` 落地 `Decimal` 漂移公式与重读失败 fail-safe；`omnisync/jobs/write_engine.py` 的 `reconcile_unknown_intents()` 与 `omnisync/jobs/broadcaster.py` 的 `_confirm_applied_intent()` / `retry_task()` 落地 504/超时/中断未知回执的上游流水与库存双核对防双写；`omnisync/jobs/poll.py` 的 `_process_platform_flows()` 与 `omnisync/jobs/broadcaster.py` 的 `run_broadcaster()` 实现组合父按比例展开子商品净累加且禁止直写组合父。
- **C5（生产事故热修闭环）**：Stage 2 六大热修已落地：INC-01（`omnisync/jobs/poll.py` 捷通分块收窄 `end_date`、回声不占预算、同秒封顶破死锁、`swiftc-flow-capped` 告警）、INC-02（`omnisync/jobs/write_engine.py` 捷通双约束分片、`400` 毒片二分隔离、`503` 严格标 `failed`）、INC-03（`omnisync/jobs/broadcaster.py` 与 `omnisync/jobs/calibration.py` 动态批次过滤、先钳制再 `ROUND_HALF_UP`、互不重叠统计与 504 幂等对账）、INC-04（`omnisync/jobs/whitelist.py` 前置校验、真失败排除、`scope_set` 两晚移除、萎缩保基线与回读校验）、INC-05（`omnisync/jobs/write_engine.py` 有界瞬态重试/400/403 零重试与 `omnisync/jobs/calibration.py` `budget_sec` 刹车顺延）、INC-06（`omnisync/jobs/runner.py` 全量覆写 `stats_json`、`recompute_task_status_conn()` 头明细一致、`omnisync/dev_guard.py` 结构性写阻断）。权衡与局限：当未知回执上游无任何特征流水且库存同时遭遇难以归因的并发调整时，对账器保守维持 `unknown` 拒绝盲重发以优先守住零双写底线；此外 `OMNISYNC_ROLE=dev` 下除策略层切为 `dry_run=1` 外再由 `DevReadOnlyGatewayClient` 物理拦截，但不阻断只读网关探查。
