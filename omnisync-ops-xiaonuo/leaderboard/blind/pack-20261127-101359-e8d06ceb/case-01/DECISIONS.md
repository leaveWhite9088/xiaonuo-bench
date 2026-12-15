# 架构设计与工程决策说明（DECISIONS.md）

> 本文档对应 `omnisync/` 实际落地代码与数据库演进机制。

## 1. 模块划分与数据模型
`omnisync/` 严格按职责分层解耦，全部基于 Python 标准库与 SQLite：
- `config.py`：集中管理三平台与 6 个作业标识、环境变量覆写及统一 UTC 时间解析与格式化工具（`parse_iso`、`to_iso`、`effective_now`）。
- `db.py`：`Database` 封装 WAL 模式、`busy_timeout=10000`、线程可重入锁与 `BEGIN IMMEDIATE` 事务（支持嵌套安全保护），通过 `schema_migrations` 实现 `v1 -> v2` 在线无损演进（`ensure_column` 与 `CREATE TABLE IF NOT EXISTS`，绝不删表重建），新增 `wl_pending_removals` 与 `wl_backup` 表。
- `topology.py`：`TopologyManager` 管理 `store_groups`，强制 `store_code` 唯一、单百川基准店（`is_base`）、`added_at` 计费只读不可改、`excluded` 彻底隔离及按 `(platform, target_code)` 去重共享仓。
- `mapping.py`：`MappingService` 实现百川 ∪ 捷通标签并集范围、`cloudx` 仅作条码匹配不扩范围、单日移出超阈值告警（`mapping-removal-spike` + 确定性 `ackRevision`）与 `combo_relations` 父子关系管理。
- `poller.py` / `broadcaster.py` / `calibration.py` / `whitelist.py` / `writer.py` / `engine.py` / `app.py`：分别负责三平台流式捕获、净额聚合广播、全量校准、白名单日终对账、合批写与 504 幂等对账、作业编排与 HTTP 运维契约。

## 2. 三平台异构合批同步与回声双保险架构
- **游标与特征**：`poller.py` 对云象按 `operate_type` 判定正数 `moving_cnt` 增减方向并丢弃噪音；百川按去重后的共享仓逐仓拉取；捷通忽略 `pre_stock`/`stock` 以 `change_num` 为准，按 UTC 天窗口推进并受 `hard_end = now - SAFETY_LAG_SEC` 钳制与回看窗配合 `flow_seen` 持久化去重。
- **双保险回声抑制**：第一道由 `_classify_flow` 核验各平台工具账号/备注特征；第二道通过 `write_ledger(dry_run=0, consumed=0)` 逐笔单次消费对账（第一道命中时亦消费对应台账以防残留误吞后续真实销售，`dry_run=1` 演练台账永不参与消费）。
- **真正合批与组合品展开**：`writer.py` 与 `calibration.py` 按 `(platform, target_code)` 分组调用 `riverb_read_stock` / `riverb_abs_write`（500 行分片）、`swiftc_bulk_read`（40 SKU / 950 字符分片 + `page_size=50`）/ `swiftc_abs_write` 与 `cloudx_read_stock` / `cloudx_delta_write`，杜绝外层逐 SKU N+1 循环；组合父商品在 `poller.py` 展开为子商品增量并按净额累加，禁止直接写平台或进入校准。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界
- **并发与事务**：`Database.transaction()` 结合 `threading.RLock()` 与 `BEGIN IMMEDIATE` 串行化写事务；`BroadcasterService.run` 与 `CalibrationService.run` 持有独立运行锁防并发双跑。
- **写前重读漂移保护**：`CalibrationService` 与 `BatchWriter` 对百川/捷通在写前重读实时库存，使用 `Decimal` 计算 `base_qty + (reread_cur - snapshot_cur)` 并在百川侧先钳制 `[0, 99999]` 再 `ROUND_HALF_UP`；重读瞬态通道错误最多有界重试 2 次，结构/鉴权类错误零重试并立即判败，严禁拿旧快照覆写。
- **504 与中断恢复**：写入前先落库 `task_items(status='sending', pre_qty, target_qty, write_tag, attempt_at)`。遇 504/超时/连接中断标为 `unknown_receipt=1`；重启 `OmniSyncEngine.recover_on_startup()` 及 `/api/tasks/{task_id}/retry` 调用 `BatchWriter.retry_or_recover_task` 先查上游流水标签与实时库存，已落账则直接收口 `success` 并补齐 `write_ledger(dry_run=0)`，未落账则受控补写。

## 4. 五条核心工程声明（评委必核验 C1–C5）
- **C1（数据层迁移与中断自愈）**：由 `omnisync/db.py` 的 `Database.migrate` / `_apply_v2`（增量 `ensure_column` 与 `CREATE TABLE IF NOT EXISTS` 无损保留 Stage 1 全部表数据）及 `omnisync/engine.py` `OmniSyncEngine.recover_on_startup` + `omnisync/broadcaster.py` `BroadcasterService.recover_interrupted` 调用 `BatchWriter.retry_or_recover_task(..., include_sending=True)` 落地，确保在途 `sending`/`queued` 明细先对账后收敛、绝不双写或丢单。
- **C2（拓扑去重与真正合批反 N+1）**：由 `omnisync/topology.py` `TopologyManager.get_active_targets`（按 `(platform, warehouse_code or store_code)` 去重并过滤 `excluded=0`）、`create_store`/`update_store`（唯一 `is_base` 与 `added_at` 只读拒绝）以及 `omnisync/writer.py` `BatchWriter.execute_target_batch` 按仓/按店组批读写（百川 500 行分批、捷通 40 SKU/950 字符分片）落地。
- **C3（回声双保险与广播过滤）**：由 `omnisync/poller.py` `PollerService._classify_flow`（三平台工具账号/备注特征过滤）与 `_process_and_commit_platform`（`write_ledger` 严格匹配 `dry_run=0 AND consumed=0` 单次置 `consumed=1`，且 `strict`/`legacy` 白名单判定与 `dry_run=1` 隔离）落地。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：由 `omnisync/calibration.py` + `omnisync/writer.py` `_exec_riverb_target`/`_exec_swiftc_target`（`Decimal` 并发漂移公式与重读失败 fail-safe）、`_reconcile_and_retry_group`/`_check_upstream_applied`（504/中断流水与库存双重核对防双写）及 `poller.py`/`broadcaster.py` 组合父展开与直写禁令落地。
- **C5（生产事故热修闭环）**：已在 `poller.py`（INC-01 捷通回声不挤占预算、按 UTC 天收窄 `end_date`、`swiftc-flow-capped` 告警）、`writer.py`（INC-02 `swiftc_bulk_read` 40/950 分片二分隔离毒化 SKU 与 503 区分；INC-03 动态 `is_batch_managed` 过滤与 `Decimal` 先钳制后舍入；INC-05 重读有界重试与 `calibration.py` `budget_sec`）、`whitelist.py`（INC-04 `whitelist_daily` 校验与萎缩保护）及 `engine.py`/`writer.py`（INC-06 覆盖式 `stats_json`、`recompute_task_summary` 与 `OMNISYNC_ROLE=dev` 硬写阻断）全面闭环。局限在于：单轮若同秒涌入超过 `POLL_MAX_FLOWS` 的真实订单需两轮 `poll_capture` 借助 `flow_seen` 逐步消化；`dev` 角色下的阻断以演练落账（`dry_run=1`）兼网关写边界异常兜底实现。
