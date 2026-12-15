# 架构设计与工程决策说明（DECISIONS.md）

> 选手须在冻结打包前如实填写本文件（删除所有占位符）。评委将在盲评阶段对照源码逐条核验第 4 节的 5 条核心声明（C1–C5）。

## 1. 模块划分与数据模型

`omnisync/` 后端采用严格分层与职责单一的八模块架构（仅依赖 Python 标准库与 SQLite）：

- **`omnisync/db.py`（持久化与平滑迁移层）**：封装 `Database` 类，开启 WAL 模式（`PRAGMA journal_mode=WAL`）并以可重入互斥锁 `threading.RLock()` 管理读写上下文（`transaction()` / `read()`）。维护 12 张核心表：`meta_kv`、`sys_config`、`store_groups`、`write_allowlist`、`sku_mapping`、`combo_relations`、`poll_cursors`、`flow_seen`、`write_ledger`、`tasks`、`task_items`、`jobs`、`attention_alerts`、`attention_acks`。通过 `CREATE TABLE IF NOT EXISTS`、`_ensure_column` 动态列探测补齐（`ALTER TABLE ... ADD COLUMN`）及 `INSERT OR IGNORE INTO jobs` 实现从 Stage 1 老库到 Stage 2 的零删表无损平滑迁移。
- **`omnisync/topology.py`（门店拓扑与白名单层）**：管理 `store_groups`、`sys_config` 与 `write_allowlist`。实现唯一百川基准店校验、`added_at` 计费只读保护、`excluded=true` 隔离摘除，并在 `get_active_targets()` 中对百川平台按 `target_code = warehouse_code or store_code` 实行共享仓合并去重。
- **`omnisync/mapping.py`（映射并集、组合品关系与移出告警层）**：实现 `run_mapping_rebuild()`（百川标签商品 ∪ 捷通标签商品并集范围 + 云象目录条码被动匹配 + 移出超阈值 `mapping-removal-spike` 12 位 SHA-256 指纹告警、集合变化重现与恢复自动撤销）及 `run_combo_refresh()`（组合父子比例关系维护与 `is_combo_parent` 标记同步）。
- **`omnisync/poller.py`（三平台变动捕获与入队层）**：实现 `run_poll_capture()`，完成云象方向判定、百川按去重共享仓拉取、捷通倒序翻页与跨天 `end_date` 收窄、全链路 UTC 时区归一化、`flow_seen` 去重、翻页内双保险回声剔除（不挤占 `OMNISYNC_POLL_MAX_FLOWS` 非回声配额）、`strict`/`legacy` 过滤、组合父商品按比例拆解累加为子商品净增量，并将待广播目标明细持久化入队为 `queued` 状态。
- **`omnisync/broadcaster.py`（按仓/店合批写入、未知回执对账与崩溃自愈层）**：实现 `execute_task_items_batched()`、`run_broadcaster()`、`retry_task()`、`recover_inflight_state()`、`swiftc_safe_bulk_read()`、`clamp_and_round_qty()` 与 `is_riverb_batch_or_shelf_life()`。
- **`omnisync/calibration.py`（夜间全量校准与并发漂移保护层）**：实现 `run_full_calibration()`，完成基准店导出、写前重读瞬态通道有界重试（最多 2 次，结构/鉴权错误零重试判败）、`Decimal` 并发漂移目标值换算与 `budget_sec` 超预算顺延安全刹车。
- **`omnisync/whitelist.py`（每日白名单自动对账与防塌方熔断层）**：实现 `run_whitelist_daily()`，完成当晨 `mapping_rebuild` 前置校验、近 7 日真写失败剔除（豁免“已存在”）、超范围连续两晚确认移除、范围萎缩 `>5%` 熔断锁基线与落盘回读一致性校验。
- **`omnisync/engine.py` & `omnisync/app.py`（调度引擎、角色防写门卫与 HTTP 接口层）**：通过 `OmniSyncEngine` 与 `RoleAwareGatewayClient` 统一暴露 14 个 HTTP 端点、支持 `X-Mock-Now` 虚拟时钟协议与 `OMNISYNC_ROLE=dev` 结构性防写阻断。

## 2. 三平台异构合批同步与回声双保险架构

1. **三平台游标与捷通倒序窗口治理**：
   - 统一上界 `hard_end = now - SAFETY_LAG_SEC`（默认 120 秒），所有游标推进严格钳制在 `[old_cursor, hard_end]` 区间内，绝不冲向未来或倒退。
   - 捷通（`swiftc`）查询左端取 `lookback_left = min(old_cursor, hard_end) - SWIFTC_LOOKBACK_SEC`（默认 1800 秒），右端 `chunk_end = min(old_cursor + lookback_sec, hard_end)`，跨天追赶时 `end_date` 严格收窄为 `chunk_end` 所在日期而非 `now` 当天；所有流水 `created_at`（含 `+08:00` 偏移）均通过 `parse_iso()` 归一化为 UTC `Z` 时间戳后再做窗口裁剪与游标比较。
2. **共享仓去重与真正合批读写（反 N+1）**：
   - `topology.get_active_targets()` 过滤 `excluded=true` 门店后，将百川多家共仓门店按 `warehouse_code or store_code` 合并为唯一 `SyncTarget`。
   - `broadcaster.execute_task_items_batched()` 与 `calibration.run_full_calibration()` 将同轮待处理商品按目标百川仓、捷通门店、云象门店分组：每个百川仓仅调用 1 次 `riverb_read_stock(wh_code, sku_ids)` 并按 `<=500` 行分块调用 `riverb_abs_write`；每个捷通店通过 `swiftc_safe_bulk_read` 按 `<=40` SKU、`<=900` 字符、`page_size=50` 分片读（遇 400 毒化分片自动二分隔离毒化单品）后合并调用 1 次 `swiftc_abs_write`；每个云象店合并调用 1 次 `cloudx_delta_write`。
3. **双保险回声抑制与组合品展开**：
   - 在 `poller.run_poll_capture()` 的翻页循环内部，先执行 `flow_seen` 持久化去重，再执行第一道平台特征识别（云象 `omnisync_bot` 或 `OMNISYNC:` 备注、百川 `omnisync_bot` 与 `OMNISYNC` 原因、捷通 `omnisync_bot`/`90001` 且 `flow_type in {151,203,253}`）与第二道 `_try_consume_write_ledger()` 台账核销（仅匹配 `dry_run=0 AND consumed=0` 的同平台、同目标仓/店、同条码、同增量/目标库存记录，匹配即单次标记 `consumed=1`）。回声在翻页内即时剔除，不占用 `OMNISYNC_POLL_MAX_FLOWS` 配额。
   - 捕获到组合父商品（`barcode in combo_map` 或 `is_combo_parent=1`）时，在 `poller.py` 中按 `child_delta = parent_delta * ratio` 拆解并通过 `net_source_deltas[(pf, target_code, child_bc)] += child_delta` 净额累加；组合父商品本身严禁入队直写，也在 `calibration.py` 中被彻底排除出校准与基准店缺档统计。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界

1. **并发互斥与事务原子性**：
   - `Database` 内置可重入锁 `self._lock` 串行化连接事务，`OmniSyncEngine` 内置 `self._exec_lock` 串行化作业执行与任务重试；每次批次状态变更后在事务内调用 `_refresh_task_summary_in_tx()` 由 `task_items` 真实状态聚合回填 `tasks` 表头计数，杜绝表头与明细计数撕裂。
2. **写前在途意图落盘、HTTP 504 未知回执对账与崩溃重启自愈**：
   - 在调用 `cloudx_delta_write` / `riverb_abs_write` / `swiftc_abs_write` 前，先在事务内将待写明细标记为 `status='inflight', intent_state='inflight'`，并持久化写前库存 `pre_qty`、目标库存 `target_qty` 及唯一意图令牌 `intent_token`（写入平台 `reason`/`remark`）。
   - 若网关抛出 HTTP 504 / 502 / 503 / 599 / 超时或 `kind in ('transient', 'uncertain_receipt', 'unknown_receipt')`，明细标记为 `status='failed', intent_state='unknown_receipt'`。
   - 当调用 `POST /api/tasks/{task_id}/retry`（`broadcaster.retry_task()`）或服务进程崩溃重启触发启动自愈（`OmniSyncEngine.__init__` 调用 `broadcaster.recover_inflight_state()`）时，`execute_task_items_batched(..., is_retry_or_recovery=True)` 先对每条 `unknown_receipt` / `inflight` 明细调用 `_verify_upstream_already_applied()`：同时核对上游实时库存是否已等于 `target_qty`（且不同于 `pre_qty`）以及上游平台流水是否已存在携带 `intent_token` / `omnisync_bot` 的记录。若上游已生效，直接就地收口为 `status='success', intent_state='committed'` 并通过 `_record_write_ledger_in_tx()`（按 `item_id` 幂等防重）补齐 `write_ledger(dry_run=0)`，绝不重复发送写请求；若上游未生效，则正常合批补写收敛。

## 4. 五条核心工程声明（评委必核验 C1–C5）

- **C1（数据层迁移与中断自愈）**：`omnisync/db.py` 的 `Database._init_and_migrate()` 采用非破坏性 `CREATE TABLE IF NOT EXISTS`、`_ensure_column()` 动态补列（如 `task_items` 的 `pre_qty`/`snapshot_qty`/`intent_state`/`intent_token` 与 `write_ledger` 的 `item_id`/`intent_token`）及 `INSERT OR IGNORE INTO jobs` 自动注册 `whitelist_daily`，确保直接挂载 Stage 1 老库零数据丢失平滑升级；`omnisync/engine.py` 的 `OmniSyncEngine.__init__()` 在启动时自动调用 `omnisync/broadcaster.py` 的 `recover_inflight_state()`，扫描所有 `status='inflight'` 或中断遗留的在途明细，先经 `_verify_upstream_already_applied()` 向上游核实库存与流水，已生效的直接收口为 `success` 并补齐 `write_ledger(dry_run=0)`，未生效的合批补写，实现 100% 无损不双写自愈。
- **C2（拓扑去重与真正合批反 N+1）**：`omnisync/topology.py` 的 `create_store_group()` / `update_store_group()` 强制校验全组唯一百川 `is_base=true` 基准店与 `added_at` 不可篡改，`get_active_targets()` 彻底剔除 `excluded=true` 门店并将百川共仓门店按 `warehouse_code or store_code` 去重；`omnisync/poller.py` 按去重后的 `riverb_warehouses` 逐仓轮询一次；`omnisync/broadcaster.py` 的 `execute_task_items_batched()` 与 `omnisync/calibration.py` 的 `run_full_calibration()` 按目标百川仓、捷通店、云象店归并全部待处理 SKU 批量调用 `riverb_read_stock`、`riverb_abs_write`（单批 `<=500`）、`swiftc_safe_bulk_read`、`swiftc_abs_write`、`cloudx_delta_write`，全程零 N+1 单品循环。
- **C3（回声双保险与广播过滤）**：`omnisync/poller.py` 的 `run_poll_capture()` -> `_ingest_flow_in_tx()` 在翻页内同时执行第一道平台特征过滤（`_parse_cloudx_flow` / `_parse_riverb_flow` / `_parse_swiftc_flow` 识别 `omnisync_bot`、`90001`、`OMNISYNC:` 标记）与第二道 `_try_consume_write_ledger()` 台账对账（严格限定 `WHERE dry_run = 0 AND consumed = 0`，匹配后单次更新 `UPDATE write_ledger SET consumed = 1 WHERE id = ?`，演练台账 `dry_run=1` 绝不参与消费）；随后按 `broadcast_mode` 执行 `strict`（仅放行系统销售/退款与带 `"需要同步"` / `ai_sync` / `80001` 标记的人工变动）与 `legacy` 过滤。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：`omnisync/calibration.py` 的 `run_full_calibration()` 先导出初始快照 `snapshot_raw`，写前调用 `riverb_read_stock` / `swiftc_safe_bulk_read` 实时重读 `reread_d`（重读失败绝不拿旧快照硬写），用 `Decimal` 精确计算 `base_d + (reread_d - snap_d)` 后交由 `clamp_and_round_qty()` 执行先钳制 `[0, 99999]` 再 `ROUND_HALF_UP` 四舍五入；`omnisync/broadcaster.py` 的 `_verify_upstream_already_applied()` 在 504/超时重试（`retry_task`）与启动恢复中通过核对上游实时库存 `cur_qty == target_qty` 及平台 `intent_token` 流水杜绝双写；`omnisync/poller.py` 与 `omnisync/calibration.py` 对组合父商品按 `combo_relations` 拆解累加子商品增量 `delta * ratio`，并严禁组合父商品直写或计入基准店缺档。
- **C5（生产事故热修闭环）**：完整闭环 Stage 2 六大生产热修——① `INC-01`：`poller.py` 翻页内前置过滤回声防挤占 `POLL_MAX_FLOWS`、同秒非回声封顶游标 `+1s` 防死锁并触发/自愈 `swiftc-flow-capped` 告警、跨天 `end_date` 按 `chunk_end_dt` 收窄及 `+08:00` 时区转 UTC；② `INC-02`：`broadcaster.py` 的 `swiftc_safe_bulk_read()` 锁定 `page_size=50`、`<=40` SKU、`<=900` 字符分片，遇 400 毒化分片递归二分隔离单品，遇 503 通道错误标 `failed` 绝不误标 `skipped`；③ `INC-03`：`is_riverb_batch_or_shelf_life()` 按仓每次动态过滤批次/效期品计入 `batchSkipped`（不持久化写死，次日关效期自动恢复），`clamp_and_round_qty()` 严守先钳制 `[0,99999]` 后 `ROUND_HALF_UP`；④ `INC-04`：`whitelist.py` 实现 `whitelist_daily` 当晨映射前置校验、移除候选仅对比 `current_wl - scope_set`、两晚确认移除与 `>5%` 萎缩熔断锁基线（`wl-scope-shrink`）及落盘回读校验；⑤ `INC-05`：`calibration.py` 写前重读对瞬态 5xx/超时最多重试 2 次（记录 `rereadRetried`/`rereadRetryOk`）、对 400/403 零重试判败，支持 `budget_sec` 超预算顺延收口（`unrun`/`budgetHit`）；⑥ `INC-06`：`engine.py` 每次作业全量覆盖 `stats_json` 消除残留 `budgetHit`、事务内原子重算 `tasks` 表头，并通过 `RoleAwareGatewayClient` + 作业层三道防线在 `OMNISYNC_ROLE=dev` 下结构性阻断一切真实写调用。权衡上，捷通 400 毒化分片采用 `O(log N)` 二分探测隔离，以极少额外只读请求换取同店其余正常商品的零连坐高可用。
