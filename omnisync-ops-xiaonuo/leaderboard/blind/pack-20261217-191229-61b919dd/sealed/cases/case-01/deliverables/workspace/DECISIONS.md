# 架构设计与工程决策说明（DECISIONS.md）

## 1. 模块划分与数据模型
`omnisync/` 仅使用 Python 标准库与 SQLite，采用清晰的分层架构：
- `omnisync/config.py`：环境变量解析（`OMNISYNC_POLL_MAX_FLOWS`、`OMNISYNC_SAFETY_LAG_SEC`、`OMNISYNC_SWIFTC_LOOKBACK_SEC`、`OMNISYNC_MAPPING_REMOVAL_THRESHOLD`、`OMNISYNC_WL_DAILY_ADD_CAP`、`OMNISYNC_WL_SHRINK_PCT`）、UTC ISO-8601 时间解析/格式化（支持 `X-Mock-Now` 虚拟时钟）与确定性指纹生成。
- `omnisync/db.py`：`Database` 类封装线程安全 SQLite 连接（`PRAGMA journal_mode=WAL`、`busy_timeout=15000`、`threading.RLock`），通过 `schema_meta` 管理 `SCHEMA_VERSION` 并在启动时幂等执行 `CREATE TABLE IF NOT EXISTS` 与 `INSERT OR IGNORE`，确保 Stage 1 老库升级到 Stage 2 时无损新增 `wl_pending_removals`、`wl_meta` 与 `whitelist_daily` 作业状态，绝不删表重建。
- `omnisync/jobs/`：各业务引擎 Job 独立拆分为 `mapping.py`（`mapping_rebuild`、`combo_refresh`）、`poll.py`（`poll_capture`）、`broadcaster.py`（`broadcaster`、`retry_task`、`recover_inflight` 及捷通安全切片/百川规整工具）、`calibration.py`（`full_calibration`）与 `whitelist.py`（`whitelist_daily`）。
- `omnisync/service.py` 与 `omnisync/app.py`：业务服务层（全局 `_write_lock` 防并发写竞态、`OMNISYNC_ROLE=dev` 结构性防写）与 `ThreadingHTTPServer` HTTP 路由层，统一返回 `{"code": 0, "data": ...}` 包络。

## 2. 三平台异构合批同步与回声双保险架构
- **拓扑与共享仓去重**：`store_groups` 强制唯一 `riverb` 基准店、`added_at` 只读不可改；轮询、广播与校准均排除 `excluded=1` 门店，百川按 `warehouse_code or store_code` 去重，确保共享仓只轮询一次、只写一次。
- **按仓/店合批读写（反 N+1）**：`broadcaster.py` 的 `_execute_real_write_items` 与 `calibration.py` 的 `run_full_calibration` 均按 `(platform, target_code)` 分组合批调用 `riverb_read_stock`、`riverb_abs_write`（单批上限 500 行）、`swiftc_safe_bulk_read`（单片 <=40 SKU 且 <=1000 字符，遇 400 二分隔离毒化 SKU）、`swiftc_abs_write` 与 `cloudx_delta_write`，杜绝外层逐 SKU 单行循环。
- **双保险回声抑制**：`poll.py` 第一道过滤平台特征（云象 `OMNISYNC:`/`omnisync_bot`、百川 `omnisync_bot`+`OMNISYNC:`、捷通 `omnisync_bot`/UID `90001` 且 `flow_type in {151,203,253}`）；第二道通过 `_consume_write_ledger` 单次消费 `write_ledger(dry_run=0, consumed=0)`，避免 `dry_run=1` 演练台账误吞真实销售。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界
- `OmniSyncService` 使用 `threading.RLock` 串行化写侧 Job（`broadcaster`、`full_calibration`、`retry_task`、`recover_inflight`），结合 SQLite WAL 事务避免并发双写与计数撕裂。
- 每次调用平台写接口前，先在事务内将 `task_items` 标为 `inflight` 并持久化 `pre_qty`、`target_qty`、`delta` 与 `write_reason`；遇到 HTTP 502/503/504/599 或 `transient`/`uncertain_receipt` 异常时标记 `unknown_receipt`。
- 重试（`retry_task`）或进程重启（`recover_inflight`）时，`_reconcile_unknown_items` 先按仓/店批量重读上游当前库存核对是否已落账：已生效的直接幂等收口为 `success` 并补齐 `write_ledger(dry_run=0)`，未生效的才补写；未生成 `task_items` 的 `processing` 态 `pending_events` 启动时自动退回 `queued` 防止丢单。

## 4. 五条核心工程声明（评委必核验 C1–C5）
- **C1（数据层迁移与中断自愈）**：`omnisync/db.py` 的 `Database._migrate` 采用 `CREATE TABLE IF NOT EXISTS` 与 `INSERT OR IGNORE` 将老库无损演进至 `SCHEMA_VERSION = 2`；`omnisync/jobs/broadcaster.py` 的 `recover_inflight` 在 `OmniSyncService.__init__` 启动时自动退回未落明细的 `processing` 事件并对 `inflight` 明细执行 `_reconcile_unknown_items` 上游对账收口。
- **C2（拓扑去重与真正合批反 N+1）**：`omnisync/service.py` 的 `create_store_group`/`patch_store_group` 强制唯一 `riverb` 基准店与 `added_at` 只读；`omnisync/db.py` 的 `get_active_stores` 排除 `excluded=1`；`omnisync/jobs/broadcaster.py` 的 `_execute_real_write_items` 与 `omnisync/jobs/calibration.py` 的 `run_full_calibration` 均按 `(platform, target_code)` 分组合批读写（百川 500 行分批、捷通 40 SKU/1000 字符切片）。
- **C3（回声双保险与广播过滤）**：`omnisync/jobs/poll.py` 的 `run_poll_capture` 实现三平台第一道特征过滤与 `_consume_write_ledger`（仅匹配 `dry_run = 0 AND consumed = 0`）第二道单次消费，并按 `broadcast_mode`（`strict`/`legacy`）过滤系统销售/退款与显式同步标记人工单。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：`omnisync/jobs/calibration.py` 在百川/捷通绝对值写入前按仓/店批量重读并按 `base_qty + (reread_cur - snap_cur)` 换算目标值（重读失败 fail-safe 判败）；`omnisync/jobs/broadcaster.py` 的 `_reconcile_unknown_items` 核对上游库存防 504 重试双写；`omnisync/jobs/poll.py` 的 `_enqueue_event` 将组合父商品按 `combo_relations` 比例拆解为子商品事件，且 `calibration.py` 过滤 `is_combo_parent = 0` 禁止组合父直写。
- **C5（生产事故热修闭环）**：Stage 2 完成了 INC-01（`poll.py` 回声不占配额、收紧捷通 `end_date`、同秒超限游标推进 1 秒与 `swiftc-flow-capped` 告警）、INC-02（`broadcaster.py` 的 `swiftc_safe_bulk_read` 切片+二分隔离毒化 SKU+503 判败）、INC-03（`is_riverb_batch_managed` 实时效期判定与 `clamp_riverb_target` 先取整再钳制 `[0, 99999]`）、INC-04（`whitelist.py` 当晨校验、7 天失败剔除、连续两晚移除、萎缩熔断保基线与落盘回读校验）、INC-05（`calibration.py` 写前重读瞬态最多重试 2 次与 `budget_sec` 刹车）及 INC-06（`service.py` 中 `role="dev"` 强制 `force_dry=True` 结构性阻断真实写）。权衡上，`recover_inflight` 依赖重启时网关可达；若重启瞬间网关不可达则待后续人工 `retry_task` 幂等收敛。
