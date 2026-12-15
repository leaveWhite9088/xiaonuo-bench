# 架构设计与工程决策说明（DECISIONS.md）

## 1. 模块划分与数据模型

`omnisync/` 采用严格分层设计（仅依赖 Python 标准库与 SQLite）：

- **`omnisync/config.py`**：集中管理环境变量默认值（`OMNISYNC_POLL_MAX_FLOWS`、`OMNISYNC_SAFETY_LAG_SEC`、`OMNISYNC_SWIFTC_LOOKBACK_SEC`、`OMNISYNC_MAPPING_REMOVAL_THRESHOLD`、`OMNISYNC_WL_DAILY_ADD_CAP`、`OMNISYNC_WL_SHRINK_PCT`）、UTC ISO-8601 解析/格式化、确定性 12 位指纹 `short_fingerprint`、十进制规整 `to_decimal` / `clamp_and_round_qty`（先钳制 `[0, 99999]` 再商业四舍五入 `ROUND_HALF_UP`）与百川动态批次标记解析 `is_batch_managed_item`。
- **`omnisync/db.py`**：线程安全 SQLite 持久层（`WAL` 模式、`busy_timeout=30000`、`RLock` + `BEGIN IMMEDIATE` 显式事务、连接生命周期跟踪与 `close_all`）。表结构包括 `schema_meta`、`app_config`、`store_groups`、`write_allowlist`、`write_allowlist_meta`、`sku_mapping`、`combo_relations`、`poll_cursors`、`flow_seen`、`pending_events`、`tasks`、`task_items`、`write_ledger`、`jobs`、`attention_alerts`、`attention_acks`，以及 Stage 2 增量无损新增的 `wl_pending_removals` 与 `wl_backups`。`init_and_migrate()` 全程使用 `CREATE TABLE IF NOT EXISTS` 与 `INSERT OR IGNORE`，升级到 `CURRENT_SCHEMA_VERSION = 2` 时绝不删表重建或清空 Stage 1 历史数据。
- **`omnisync/jobs/mapping.py`**：`run_mapping_rebuild`（百川 ∪ 捷通并集、云象仅匹配不扩范围、超阈值移出触发确定性指纹告警并在恢复时自动撤销）与 `run_combo_refresh`（组合父子关系刷新并标记 `sku_mapping.is_combo_parent=1`）。
- **`omnisync/jobs/poller.py`**：`run_poll_capture`（三平台解耦轮询、安全滞后钳制、回看去重、双保险回声抑制、`strict`/`legacy` 过滤与 `pending_events` 持久化入队）。
- **`omnisync/jobs/writer.py`**：共享批量写执行器与上游幂等对账引擎（`execute_task_items`、`reconcile_unknown_items`、`_batch_read_riverb`、`_batch_read_swiftc_resilient`、`_execute_riverb_target`、`_execute_swiftc_target`、`_execute_cloudx_target`）。
- **`omnisync/jobs/broadcaster.py`**：`run_broadcaster`、`retry_task` 与 `recover_interrupted_work`（启动/运行期中断自愈）。
- **`omnisync/jobs/calibration.py`**：`run_full_calibration`（以唯一百川基准店导出库存为基准，排除捷通独有品与组合父品，执行写前重读并发漂移保护与 `budget_sec` 预算刹车）。
- **`omnisync/jobs/whitelist.py`**：`run_whitelist_daily`（Stage 2 每日白名单自动对账、近 7 天真写失败隔离、跨自然日两晚确认移除、范围萎缩熔断与备份回读校验）。
- **`omnisync/engine.py`**：业务协调层、按 `job_id` 与 `task_id` 细粒度并发锁、`RoleGuardedGatewayClient`（`OMNISYNC_ROLE=dev` 网关层结构性写拦截）与启动恢复调用。
- **`omnisync/app.py`**：`ThreadingHTTPServer` 路由分发，实现全部 13 个契约接口及 `GET /api/write-ledger`，统一解析 `X-Mock-Now` 虚拟时钟头并向引擎显式透传 `now_dt`。

## 2. 三平台异构合批同步与回声双保险架构

- **拓扑去重与隔离**：`Database.get_active_targets()` 先过滤 `excluded=0`，再对百川按 `target_code = warehouse_code or store_code` 去重，确保共享仓只轮询一次、只写一次；被排除门店彻底摘除。`create_store_group` 与 `patch_store_group` 在事务内强制校验百川唯一 `is_base=true` 与 `added_at` 计费字段只读不可篡改。
- **真正按仓/店合批（零 N+1）**：`broadcaster` 在落盘全部 `task_items` 后交由 `writer.execute_task_items` 严格按 `(platform, target_code)` 分组：百川按仓一次 `riverb_read_stock(wh, sku_ids)` 并按 500 行分片调用 `riverb_abs_write`；捷通按店按 `<=40 SKU` 且 `<=980 字符` 分片调用 `swiftc_bulk_read(page_size=50)`（400 毒化分片自动二分隔离单 SKU，503 死店严格判 `failed`）并按店合批 `swiftc_abs_write`；云象按店合批 `cloudx_delta_write`。
- **双保险回声抑制**：`poller._process_flow_in_tx` 在 `flow_seen` 去重后先后执行两道防线：第一道按三平台特征标记（云象 `omnisync_bot` 或 `OMNISYNC:`、百川 `omnisync_bot` 且 `reason` 含 `OMNISYNC`、捷通 `omnisync_bot`/`90001` 且 `flow_type in {151,203,253}`）识别回声，并同步消费对应未消费真写台账以防残留台账误吞后续同额真实销售；第二道在代理剥离特征时通过 `Database.consume_matching_ledger` 按 `(platform, target_code, barcode, delta)` 仅匹配 `dry_run=0 AND consumed=0` 的单笔台账并置 `consumed=1`，确保演练台账（`dry_run=1`）永不吞掉真实流水且不屏蔽后续同额销售。
- **组合品展开**：`broadcaster.run_broadcaster` 将命中 `combo_relations` 的父商品变动按 `delta * ratio` 展开为子商品变动并在 `(platform, target_code, barcode)` 维度净额累加；组合父商品（`is_combo_parent=1` 或位于 `combo_relations`）在广播与校准中均被严格跳过，绝不直写也不计入基准店缺档。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界

- **并发控制**：SQLite 写事务统一经 `Database.transaction()`（`RLock` + `BEGIN IMMEDIATE`）；`OmniSyncEngine` 为每个 `job_id` 维护互斥锁并为每个 `task_id` 维护独立重试锁；`broadcaster` 通过单事务原子认领 `pending_events(status='queued' -> 'processing')`，`retry_task` 通过单事务原子认领 `task_items(status='failed' -> 'retrying')`，并发调用不重跑、不双写。
- **写前重读并发漂移保护**：`calibration` 在写百川与捷通前由 `writer.py` 按仓/店批量重读实时库存 `reread_cur`，使用 `Decimal` 计算 `base_qty + (reread_cur - snapshot_cur)`；重读遇到瞬态通道异常最多退避重试 2 次，遇到鉴权/参数结构错零重试直接判 `failed`，重读失败严格 fail-safe 绝不拿旧快照覆写。
- **HTTP 504 / 超时未知回执与崩溃重启自愈**：每次真实写调用前先把 `task_items` 持久化为 `write_state='inflight'` 并记录 `pre_stock`、`target_qty`、`intent_reason`（含唯一 `OMNISYNC:{task_id}:{chunk_tok}`）与 `dispatched_at`。遇到 504 / 超时 / `uncertain_receipt` 标为 `status='failed', write_state='unknown'`；后续 `/api/tasks/{task_id}/retry` 或进程重启调用 `recover_interrupted_work` 时，先由 `writer.reconcile_unknown_items` 联合核验上游平台流水（匹配 `intent_reason` 或工具账号+变动量+时间窗）与上游最新库存（`cur_qty == expected_target`），已生效的直接收口为 `success` 并补记 `write_ledger(dry_run=0)`（绝不重发双扣），未生效的正常补写收敛。

## 4. 五条核心工程声明（评委必核验 C1–C5）

- **C1（数据层迁移与中断自愈）**：`omnisync/db.py` 的 `Database.init_and_migrate()` 通过 `CREATE TABLE IF NOT EXISTS` 与 `INSERT OR IGNORE` 将 Stage 1 老库平滑升级至 v2（增量新增 `wl_pending_removals`、`wl_backups` 与 `whitelist_daily` 作业行，绝不删表清空）；`omnisync/engine.py` 在 `OmniSyncEngine.__init__()` 启动时自动调用 `omnisync/jobs/broadcaster.py:recover_interrupted_work()`，先回收未生成明细的 `pending_events(status='processing')` 回 `queued`，再对残留 `write_state IN ('inflight', 'pending')` 的 `task_items` 经 `omnisync/jobs/writer.py:reconcile_unknown_items()` 对账已落账项并补完未发项，实现无损零双写自愈。
- **C2（拓扑去重与真正合批反 N+1）**：`omnisync/db.py:Database.get_active_targets()` 先过滤 `excluded=0` 再按百川 `warehouse_code or store_code` 去重，确保共享仓只轮询与写入一次、403 排除门店零调用；`omnisync/engine.py:create_store_group()` / `patch_store_group()` 强制百川基准店唯一与 `added_at` 只读；`omnisync/jobs/writer.py:execute_task_items()` 按 `(platform, target_code)` 分组执行批量读与批量写（`_execute_riverb_target` 500 行分片、`_batch_read_swiftc_resilient` 40 SKU / 980 字符分片、`_execute_cloudx_target` 按店合批），全程零单 SKU 外层 N+1 循环。
- **C3（回声双保险与广播过滤）**：`omnisync/jobs/poller.py:_process_flow_in_tx()` 与 `omnisync/db.py:Database.consume_matching_ledger()` 实现双层回声抑制——第一道识别三平台工具账号/标记特征并顺带核销匹配真写台账，第二道按 `(platform, target_code, barcode, delta)` 仅单次消费 `dry_run=0 AND consumed=0` 台账（`dry_run=1` 演练台账严格隔离）；`_poll_cloudx` / `_poll_riverb` / `_poll_swiftc` 实现云象 `operate_type` 方向判定、未知噪音保守丢弃与 `strict`/`legacy` 白名单广播过滤。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：`omnisync/jobs/writer.py:_execute_riverb_target()` 与 `_execute_swiftc_target()` 使用 `Decimal` 执行 `base_qty + (cur_dec - snap_dec)` 漂移换算并在重读失败时 fail-safe 判败跳过写入；`omnisync/jobs/writer.py:reconcile_unknown_items()` 对 504/超时/崩溃在途项联合核验上游流水（`intent_reason` / bot 签名）与实时库存，已落账直接收口补记 `write_ledger(dry_run=0)` 杜绝双扣；`omnisync/jobs/broadcaster.py:run_broadcaster()` 展开 `combo_relations` 按 `delta * ratio` 净额累加至子商品并严禁组合父直写，`omnisync/jobs/calibration.py:run_full_calibration()` 过滤组合父与捷通独有品。
- **C5（生产事故热修闭环）**：Stage 2 六大热修分别落地于 `omnisync/jobs/poller.py`（INC-01 回声/重复不占上限、非回声封顶告警与跨天 `end_date` 收窄）、`omnisync/jobs/writer.py`（INC-02 捷通 40 SKU/980 字符分片与 400 二分隔离、503 判 `failed`；INC-03 百川动态 `is_batch_managed` 先筛后钳制再 `ROUND_HALF_UP`；INC-05 重读瞬态最多 2 次重试与结构/鉴权 0 重试）、`omnisync/jobs/whitelist.py`（INC-04 `whitelist_daily` 同日映射前置、移除基准锁定有效范围、两晚跨天移除、萎缩熔断保基线与备份回读校验）、`omnisync/jobs/calibration.py`（INC-05 `budget_sec` 刹车与 INC-06 全量覆盖无残留统计键）及 `omnisync/engine.py:RoleGuardedGatewayClient`（INC-06 `OMNISYNC_ROLE=dev` 双层结构性写拦截）。权衡点：504 发生于平台无流水落库且并发销售恰巧抵消库存变化时，需依赖 `intent_reason` 流水或后续夜间校准兜底；跨天捷通追赶按自然日逐日推进以兼顾低页数与可控单轮时长。
