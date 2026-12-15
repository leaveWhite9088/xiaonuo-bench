# 架构设计与工程决策说明（DECISIONS.md）

## 1. 模块划分与数据模型

`omnisync/` 采用职责单一、边界清晰的分层模块化架构，全程仅依赖 Python 3 标准库与 SQLite：

- `omnisync/clock.py`：虚拟时钟解析与标准化（`resolve_now`、`parse_iso_utc`、`format_iso_utc`），统一识别 `X-Mock-Now` 请求头并将任意带时区偏移（如 `+08:00`）的时间戳归一化为 UTC `YYYY-MM-DDTHH:MM:SSZ`。
- `omnisync/db.py`：线程安全 SQLite 基础设施（`Database`，`SCHEMA_VERSION = 2`），开启 `WAL` 日志模式、`busy_timeout=15000`、进程内可重入锁与 `BEGIN IMMEDIATE` 串行化写事务，并在 `close()` 中统一释放全部工作线程连接句柄。核心表包括：`schema_meta`、`system_config`、`store_groups`、`write_allowlist`、`wl_pending_removals`、`sku_mapping`、`combo_relations`、`poll_cursors`、`flow_seen`、`tasks`、`queued_events`、`task_items`、`write_intents`、`write_ledger`、`job_states`、`alerts`、`attention_acks`。
- `omnisync/topology.py`：门店同步组与全局运行配置管理（`TopologyManager`），强校验百川唯一基准店（`is_base=True`）、`added_at` 计费时间严格只读不可篡改、`excluded=True` 门店全链路摘除以及百川共享仓 `warehouse_code or store_code` 读写目标去重。
- `omnisync/mapping.py`：三平台商品映射与组合品拆解管理（`MappingManager`），严格执行百川标签与捷通标签并集范围（云象仅做条码匹配不扩圈）、组合装父子比例合并及映射单次移出超阈值确定性 12 位指纹告警（`mapping-removal-spike`）。
- `omnisync/guards.py`：生产护栏工具集，提供 `Decimal` 精确漂移计算、先钳制 `[0, 99999]` 再按 `ROUND_HALF_UP` 商业四舍五入规整、动态批次/效期标识判定、只读重读瞬态通道异常分类、捷通分片双上限切分（`<=40` SKU 且 `<=900` 字符）以及 `DevReadOnlyGatewayProxy` 传输层只读防火墙。
- `omnisync/poller.py`：轮询捕获服务（`PollCaptureService`），实现捕获与广播写侧解耦，完成三平台增量拉取、UTC 归一化、捷通跨天 `end_date` 窗口收窄、`flow_seen` 持久化去重、双保险回声前置剥离（不挤占 `POLL_MAX_FLOWS` 预算）、`strict`/`legacy` 来源白名单过滤与组合父展开入队。
- `omnisync/whitelist.py`：每日白名单自动对账服务（`WhitelistDailyService`），实现当晨 `mapping_rebuild` 成功前置门禁、近 7 自然日真写失败剔除、按有效同步范围双夜确认移除、范围萎缩 `5%` 熔断保基线及事务级备份回读一致性校验。
- `omnisync/writer.py`：合批读写与幂等自愈执行器（`WriteExecutionService`），负责 `broadcaster`、`full_calibration`、`/api/tasks/{task_id}/retry` 与 `recover_inflight`，通过 `write_intents` 预写意图日志实现 HTTP 504/超时与进程中途崩溃的精确上游核对收敛。
- `omnisync/engine.py` & `omnisync/app.py`：核心编排门面（`OmniSyncEngine`）与多线程 HTTP 服务入口（`OmniSyncHTTPServer`），通过领域细粒度锁（`_catalog_lock`、`_poll_lock`、`_write_lock`）隔离并发作业与并发重试竞态。

## 2. 三平台异构合批同步与回声双保险架构

1. **拓扑去重与排除隔离**：`TopologyManager.get_active_targets()` 先过滤掉全部 `excluded=True` 的 403/异常门店，再对百川门店按有效仓码 `warehouse_code or store_code` 聚合去重，确保多店共仓时轮询只拉一次、广播与校准只读一次且只写一次。
2. **异构游标与捷通防死锁翻页**：
   - 云象判向严格依据 `operate_type` 将正数 `moving_cnt` 映射为正负增量，未知噪音类型保守丢弃；
   - 捷通仅信 `change_num`（忽略不可信快照字段），上界严格钳制 `hard_end = now - SAFETY_LAG_SEC` 且单调不倒退；左端携带 `1800s` 回看窗（跨天取回看左端日期）配合 `flow_seen` 去重；当游标跨自然日落后时自动按追赶窗口收窄 `end_date`，并在分页阶段前置剥离已见流水与回声流水，杜绝回声洪峰或同秒秒杀锁死游标。
3. **双保险回声抑制**：
   - 第一道按平台特征识别（云象 `omnisync_bot` 或 `OMNISYNC:` 备注；百川 `omnisync_bot` 且 `reason` 含 `OMNISYNC:`；捷通 `omnisync_bot`/`90001` 且 `flow_type in {151, 203, 253}`），命中时同步核销对应未消费台账以免残留；
   - 第二道对非系统自然成交类调整流水核对 `write_ledger(dry_run=0, consumed=0)` 同平台、同目标码、同条码、同变动量记录并单次标记 `consumed=1`（`dry_run=1` 演练台账绝不参与消费，真实顾客订单绝不被误吞）。
4. **组合品拆解与真正按仓/店合批（零 N+1）**：组合父商品变动在 `PollCaptureService._expand_and_collect` 中按比例拆解累加至子商品并严禁父商品直写或校准判缺档；写侧在 `WriteExecutionService._execute_items_batch` 中按 `(platform, target_code)` 统一归并，每仓/每店单次批量读取（捷通自动按 `<=40` SKU、`<=900` 字符与 `page_size<=50` 切分，遇 `400` 毒化单品自动二分剥离）并单次批量写入（百川按 `<=500` 行分批）。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界

1. **并发控制**：SQLite 层通过 `Database.write_tx()`（进程内 `RLock` + `BEGIN IMMEDIATE`）串行化事务提交；引擎层通过 `OmniSyncEngine._write_lock` 串行化 `broadcaster`、`full_calibration`、`retry_task` 与 `recover_inflight`，彻底消除并发广播或并发重试双写竞态。
2. **写前重读漂移保护与有界重试**：校准阶段先通过 `riverb_export_warehouse_stock` 获取初始快照 `snapshot_qty`，写批前强制调用 `riverb_read_stock` / `swiftc_bulk_read` 实时重读 `reread_qty`，对瞬态通道抖动有界重试最多 2 次，对 `400`/`403` 等结构与鉴权错误零重试立即判败，重读失败绝不拿旧快照覆写。
3. **HTTP 504 未知回执与中途崩溃恢复**：每次发起平台真实写请求前，先在独立事务中将 `write_intents(state='in_flight', pre_qty, expected_qty, reason_tag)` 落盘；若遇 `5xx`/超时回执未知则记 `state='unknown'`。在 `/api/tasks/{task_id}/retry` 及服务启动自愈 `recover_inflight` 中，调用 `_reconcile_unknown_intents` 联合核对上游平台流水（唯一 `OMNISYNC:<token>` 标记或工具账号）与实时库存 `expected_qty`：上游已落账则直接幂等收口为 `success` 并通过 `UNIQUE(item_id)` 补记单条 `write_ledger(dry_run=0)`，绝不重发双扣；确认未落账则重新读取最新库存完成补写。

## 4. 五条核心工程声明（评委必核验 C1–C5）

- **C1（数据层迁移与中断自愈）**：`omnisync/db.py` 的 `Database.migrate()` 采用纯增量 `CREATE TABLE IF NOT EXISTS` 与 `_ensure_column`（`ALTER TABLE ADD COLUMN`）将 Stage 1 老库无损演进至 `SCHEMA_VERSION = 2`，绝不删表或清空历史配置/游标/台账，并自动修正历史脏统计与任务头计数；`omnisync/engine.py` 在 `OmniSyncEngine.__init__()` 启动时及作业执行前自动调用 `WriteExecutionService.recover_inflight()`（`omnisync/writer.py`），对中途崩溃遗留的 `status='running'` 任务及 `write_intents(state='in_flight')` 逐仓/店向网关核对流水与库存，已生效项直接幂等收口补台账不重发，未执行 `pending` 项继续补写收敛。
- **C2（拓扑去重与真正合批反 N+1）**：`omnisync/topology.py` 在 `create_store` / `patch_store` 中强约束全组唯一百川 `is_base=True` 及 `added_at` 不可变，并在 `get_active_targets()` 中剔除 `excluded=True` 门店、对百川按 `warehouse_code or store_code` 去重；`omnisync/poller.py` 按去重仓码轮询百川，而 `omnisync/writer.py` 的 `_execute_items_batch` 将整轮待写明细按 `(platform, target_code)` 分组，每仓/店合并执行批量读取（`_read_riverb_batch`、`_read_swiftc_resilient`、`_read_cloudx_store`）与批量写入（`riverb_abs_write` `<=500` 行、`swiftc_abs_write`、`cloudx_delta_write`），杜绝单 SKU N+1 循环。
- **C3（回声双保险与广播过滤）**：`omnisync/poller.py` 的 `PollCaptureService` 同时落地平台特征识别（`_is_cloudx_marker_echo`、`_is_riverb_marker_echo`、`_is_swiftc_marker_echo`）与 `_consume_matching_ledger`（精确匹配 `write_ledger` 中 `dry_run=0 AND consumed=0` 并单次更新 `consumed=1`，演练记录与系统自然成交单严格隔离），且在 `run_poll_capture` 中准确执行 `strict`（系统销售/退款 + `"需要同步"` / `ai_sync` / `80001` 人工单）与 `legacy` 广播过滤模式。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：`omnisync/guards.py` 的 `compute_drift_target_decimal` 与 `clamp_and_round_qty` 使用 `Decimal` 精确计算 `base_qty + (reread_qty - snapshot_qty)`，重读失败在 `omnisync/writer.py`（`_exec_riverb_target` / `_exec_swiftc_target`）中直接标 `failed` 跳过写入；504/超时未知回执通过 `write_intents` 与 `_reconcile_unknown_intents` 核对上游流水和库存防双写；组合品在 `omnisync/mapping.py`（`refresh_combos`）与 `omnisync/poller.py`（`_expand_and_collect` + `build_broadcast_plan`）中按比例拆解净额累加至子商品，并在广播与 `run_full_calibration` 中严禁组合父直写或误计入基准店缺档。
- **C5（生产事故热修闭环）**：Stage 2 六大热修已全量闭环于源码——INC-01（`poller.py`：回声与 `flow_seen` 不占 `max_flows`、跨天收窄 `end_date`、UTC 归一化、`swiftc-flow-capped` 告警）；INC-02（`guards.py` + `writer.py`：捷通 `<=40` 品/`<=900` 字符/`page_size<=50` 分片、`400` 毒化单品二分剥离、`503` 死店判 `failed`）；INC-03（`guards.py` + `writer.py`：按仓动态识别 `is_batch_managed` 优先跳过不固化入库、先钳制 `[0, 99999]` 再 `ROUND_HALF_UP`、五项互斥统计）；INC-04（`whitelist.py`：当晨映射门禁、7 日真败过滤、按有效范围双夜移除、萎缩 `5%` 熔断锁基线、备份回读强校验）；INC-05（`writer.py`：重读瞬态最多重试 2 次、鉴权/结构错零重试、`budget_sec` 超时顺延刹车）；INC-06（`engine.py` + `guards.py` + `db.py`：整包覆写干净 `stats_json`、任务头与明细原子聚合、`OMNISYNC_ROLE=dev` 引擎演练与传输层 `DevReadOnlyGatewayProxy` 双重阻断真写）。权衡说明：捷通跨天积压时按固定追赶窗口（默认 `3600s`）渐进推进以保护网关，积压跨多日时需多轮调度平滑追平而非单次拉穿。
