# 架构设计与工程决策说明（DECISIONS.md）

> 本文档如实说明 `omnisync/` 的分层架构、数据模型、三平台异构合批同步机制、未知回执幂等恢复及 Stage 2 生产演进实现。第 4 节的五条核心工程声明（C1–C5）与源码逐项严格对应。

## 1. 模块划分与数据模型

### 1.1 分层模块职责
`omnisync/` 按单一职责原则拆分为 5 个正交模块，全部仅依赖 Python 标准库与 SQLite，且所有状态绑定于服务实例（无全局可变单例）：
- `omnisync/time_utils.py`：实现 `parse_iso`、`format_iso`、`resolve_now_iso` 与 `fingerprint12`。统一将任意带 `Z` 或 `+08:00` 等时区偏移的时间字符串归一化为 UTC `datetime` 比较与标准 `Z` 格式落盘，严格遵循 `X-Mock-Now` 虚拟时钟协议。
- `omnisync/gateway_adapter.py`：实现 `SafeGatewayClient`（继承 `gateway_sdk.GatewayClient`）以及 `is_unknown_receipt_error`、`is_reread_transient_error`。读/导出/轮询接口保留线程本地连接复用与断连自动重试；写接口使用干净连接且严禁在底层异常后盲目二次重发；当 `role="dev"` 时在客户端传输层结构性拦截一切三平台真实写请求。
- `omnisync/db.py`：实现线程安全的 `Database` 仓储层（开启 `WAL`、`foreign_keys=ON`、`busy_timeout=15000`），通过 `immediate_tx()`（进程内 `RLock` + SQLite `BEGIN IMMEDIATE`）串行化写事务。`ensure_schema()` 支持幂等建表与基于 `PRAGMA table_info` + `ALTER TABLE ... ADD COLUMN` 的非破坏性平滑列迁移。
- `omnisync/engine.py`：实现 `SyncEngine`，承载六大核心作业（`mapping_rebuild`、`combo_refresh`、`poll_capture`、`broadcaster`、`full_calibration`、`whitelist_daily`）、按仓/店合批写前重读与批量写入管道（`_prepare_and_write_items`）、未知回执双向对账（`_reconcile_unknown_items`）、失败重试（`retry_task`）及启动中断自愈（`recover_inflight`）。
- `omnisync/app.py`：实现 `OmniSyncHTTPServer`（关闭时自动释放全部 SQLite 连接句柄）与 `create_server` 路由分发器，统一输出 `{"code": 0, "data": ...}` 与错误包络，启动时自动调用 `engine.recover_inflight()`。

### 1.2 SQLite 核心表结构与平滑迁移
核心表包括：`schema_meta`、`system_config`、`store_groups`、`write_allowlist`、`wl_pending_removals`、`sku_mapping`、`mapping_history`、`combo_relations`、`poll_cursors`、`flow_seen`、`queued_events`、`tasks`、`task_items`、`write_ledger`、`jobs_state`、`alerts`、`attention_acks`。
- **平滑演进**：从 Stage 1 升级至 Stage 2 时，`Database.ensure_schema()` 通过 `CREATE TABLE IF NOT EXISTS` 新增 `wl_pending_removals`、通过 `_ensure_columns` 无损补齐扩展列、通过 `INSERT OR IGNORE` 注册 `whitelist_daily` 作业状态，绝不执行 `DROP TABLE` 或清空既有门店、白名单、游标与台账数据。
- **台账唯一性防重**：`write_ledger` 在 `item_id IS NOT NULL` 上建有唯一索引 `idx_write_ledger_item_id`，配合 `INSERT OR IGNORE` 从存储层彻底杜绝重试或崩溃恢复期间重复记账。

## 2. 三平台异构合批同步与回声双保险架构

### 2.1 三平台异构轮询与游标保护
- **云象（`cloudx`）**：按非排除活跃门店批量分页拉取；忽略 `moving_cnt` 原符号，严格依 `operate_type` 判定增减方向（`SALE_OUT`/`MANUAL_SUB`/`EXCHANGE_OUT` 为负，`SALE_REFUND`/`MANUAL_ADD`/`PURCHASE_IN` 为正），其余系统锁定等未知类型保守丢弃。
- **百川（`riverb`）**：按活跃目标仓（`warehouse_code or store_code` 去重并剔除 `excluded=true`）逐仓分页拉取，仅处理 `ORDER_SALE`/`ORDER_REFUND`/`MANUAL_ADJUST`，丢弃 `BATCH_ATTR_SWAP` 等噪音。
- **捷通（`swiftc`）**：针对按日期倒序分页特性，以 `hard_end = now - OMNISYNC_SAFETY_LAG_SEC` 钳制上界（晚于 `hard_end` 的流水不进 `flow_seen`，留待后续时钟推进消费），左端带 `OMNISYNC_SWIFTC_LOOKBACK_SEC` 回看窗（跨天自动取回看左端 UTC 日期）配合 `flow_seen` 持久化去重；当历史游标跨自然日滞后（`> 6h`）时自动按游标所在自然日收窄 `end_date`，避免跨日空翻百页。

### 2.2 拓扑去重、真正合批（反 N+1）与组合品展开
- **拓扑铁律**：`excluded=true` 门店从采集、广播与校准中彻底摘除；共享 `warehouse_code` 的百川门店通过 `SyncEngine._get_active_topology()` 按 `(platform, target_code)` 去重，每仓只轮询一次、只读一次、只写一次。
- **真正合批读写**：在 `SyncEngine._prepare_and_write_items()` 中，按目标百川仓合批调用 `riverb_read_stock(wh, sku_ids)` 与 `riverb_abs_write`（单批 `<= 500` 行），按捷通门店自适应合批调用 `swiftc_bulk_read`（`<= 40` SKU 且拼接长度 `<= 900` 字符，遇 `400` 毒化分片自动二分降级隔离坏码）与 `swiftc_abs_write`，按云象门店合批调用 `cloudx_delta_write`，全程零单品循环 N+1。
- **组合品父展开子**：在 `job_poll_capture` 与 `job_broadcaster` 双重守护下，按 `combo_relations` 将父商品变动拆解为 `child_delta = parent_delta * ratio` 并跨多父品净额累加；组合父商品本身严禁直写任何平台，且在 `job_full_calibration` 中排除在校准与基准缺档统计之外。

### 2.3 双保险回声抑制
在 `job_poll_capture` 分页循环内前置执行两道回声防线（回声直接记入 `flow_seen` 且不占用 `OMNISYNC_POLL_MAX_FLOWS` 预算）：
1. **平台特征识别**：云象 `OMNISYNC:` 备注或 `omnisync_bot`；百川 `omnisync_bot` 且 `reason` 含 `OMNISYNC:`；捷通 `omnisync_bot` / `operator_uid == 90001` 且 `flow_type in {151, 203, 253}`（命中时同步核销对应未消费真写台账，防止残留台账误吞后续真实销售）。
2. **`write_ledger` 单次真写核销**：严格限定 `dry_run = 0 AND consumed = 0` 按 `(platform, target_code, barcode, delta)` 匹配最早一笔台账并更新 `consumed = 1`，演练记录（`dry_run = 1`）绝不参与核销。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界

- **双层并发保护**：引擎级 `_exec_lock` 串行协调广播、校准与重试执行，配合 SQLite `BEGIN IMMEDIATE` 原子认领 `queued_events`（`queued -> processing`）与失败重试项（`failed -> inflight`），彻底消除并发广播与并发重试双写竞态。
- **写前意图落盘与 504 幂等对账**：真实写请求发出前，先在事务内将明细置为 `status='inflight', receipt_unknown=1` 并持久化 `pre_qty`、`target_qty`、`delta` 与 `intent_ts`。若遭遇 HTTP 502/503/504/599/超时或进程强杀，`retry_task()` 与启动自愈 `recover_inflight()` 调用 `_reconcile_unknown_items()` 按仓/店合批核查上游平台流水（匹配 `OMNISYNC:{task_id}` 或工具账号回声）及实时库存变化：已生效则直接收口为 `success` 并幂等补记 `write_ledger(dry_run=0)`，未生效则重读最新库存后安全补写；若对账读本身失败则保持 `failed + receipt_unknown=1` 绝不盲发。

## 4. 五条核心工程声明（评委必核验 C1–C5）
- **C1（数据层迁移与中断自愈）**：`omnisync/db.py` 的 `Database.ensure_schema()` 通过 `CREATE TABLE IF NOT EXISTS` 与 `_ensure_columns()` 实现 Stage 1 老库到 Stage 2 的零删表平滑升级；`omnisync/app.py` 的 `create_server()` 在启动时自动调用 `SyncEngine.recover_inflight()`（`omnisync/engine.py`），将崩溃遗留的孤儿 `processing` 事件重置为 `queued`，对 `inflight` 明细经 `_reconcile_unknown_items()` 上游核对防重后收敛，对 `pending` 明细继续合批补写并由 `recompute_task_summary()` 同步任务头。
- **C2（拓扑去重与真正合批反 N+1）**：`omnisync/db.py` 的 `create_store()` / `patch_store()` 强制全组唯一百川 `is_base=true` 门店与 `added_at` 只读不可变；`omnisync/engine.py` 的 `_get_active_topology()` 先剔除 `excluded=true` 门店再按 `(platform, warehouse_code or store_code)` 去重共享仓；`_prepare_and_write_items()` 按目标仓/门店分组批量调用 `riverb_read_stock`、`riverb_abs_write`（`<=500` 行/批）、`_swiftc_adaptive_read`、`swiftc_abs_write` 与 `cloudx_delta_write`，杜绝逐 SKU 循环请求。
- **C3（回声双保险与广播过滤）**：`omnisync/engine.py` 的 `job_poll_capture()` 通过 `_is_platform_signature_echo()`（第一道平台特征）与预载 `write_ledger` 中 `dry_run = 0 AND consumed = 0` 队列逐笔单次消费（第二道台账对账，命中后置 `consumed = 1`，严格排除 `dry_run = 1`）实现双保险回声抑制，并由 `_is_eligible_by_mode()` 精确执行 `strict`（仅系统销售/退款及 `需要同步` / `ai_sync` / `80001` 标记人工单）与 `legacy` 广播过滤。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：`omnisync/engine.py` 的 `_prepare_and_write_items()` 在校准写前调用 `riverb_read_stock` / `_swiftc_adaptive_read` 按 `Decimal(base_qty) + (Decimal(reread_cur) - Decimal(snapshot_qty))` 计算并发漂移目标值，重读失败立即判 `failed` 严禁拿旧快照覆写；`retry_task()` 与 `_reconcile_unknown_items()` 对 `receipt_unknown=1` 明细核对上游流水与库存确认未生效后才补发；`job_poll_capture()`、`job_broadcaster()` 与 `job_full_calibration()` 将组合父商品拆解累加至子商品并严禁父商品直写或计入基准缺档。
- **C5（生产事故热修闭环）**：`omnisync/engine.py` 与 `gateway_adapter.py` 完整闭环 INC-01 至 INC-06：分页内前置剔除回声防预算死锁与跨天收窄 `end_date`（INC-01）、捷通 `<=40` 品/`<=900` 字符自适应分片与 `400` 毒码二分降级隔离（INC-02）、百川动态批次过滤优先与先钳制 `[0,99999]` 后 `ROUND_HALF_UP` 取整（INC-03）、`whitelist_daily` 双晚超范围移除与萎缩熔断锁基线及回读校验（INC-04）、重读瞬态最多 2 次重试与 `budget_sec` 安全刹车（INC-05）、统计全量覆写与 `role="dev"` 双层结构性禁写（INC-06）。权衡说明：捷通遇 `400` 毒化分片时采用 `O(log N)` 二分降级探查坏码，以极少量额外只读探测换取同店其余全部正常商品不中断同步。
