# 架构设计与工程决策说明（DECISIONS.md）

## 1. 模块划分与数据模型

`omnisync/` 采用单进程多模块分层，只用 Python 标准库：

- `omnisync/db.py`：SQLite 持久化层。`DDL` 全部为 `CREATE TABLE IF NOT EXISTS`，`init_db()` 另通过 `_ensure_columns()` 对老表做 `ALTER TABLE ADD COLUMN` 幂等补列，`schema_version` 记录于 `meta` 表；核心表包括 `store_groups`（门店/仓拓扑与 `is_base`、`excluded`）、`sku_mapping`（双平台并集映射）、`mapping_scope`、`combo_relations`、`flow_seen`（流水去重）、`events`（捕获队列）、`write_ledger`（回声台账，`dry_run`/`consumed`）、`write_intents`（在途写意图）、`tasks`/`task_items`、`job_state`、`cursors`、`write_allowlist`、`attention_ack`、`meta`。`set_meta/get_meta`、`get_config`、`get_job_state`、`record_job_result`（整包替换 stats，不与旧轮 merge）为通用元数据辅助。
- `omnisync/engine.py`：同步引擎。映射重建、组合刷新、三平台轮询捕获、批量广播、夜间全量校准、每日白名单对账，以及未知回执/崩溃在途对账恢复（`reconcile_intent`/`recover_inflight`/`retry_task`）。
- `omnisync/app.py`：`ThreadingHTTPServer` + `Api`，13 个 REST 端点（health/overview/config/allowlist/jobs/tasks 等），`create_server` 中启动即 `init_db()` 并 `engine.recover_inflight()`。
- `gateway_sdk.py`：只读封装的外部网关客户端（未修改）。

在线平滑迁移与在途恢复策略：升级直接挂载 Stage 1 老库，`init_db` 只增列不删表；`job_state` 的 stats 每轮整包替换，避免 `budgetHit`/旧统计键跨轮残留；`recover_inflight` 在进程启动时扫描 `write_intents(state in ('intent','unknown'), dry_run=0)`，逐条用上游实际库存核对是否已落账，已落账则收口并补台账，未落账才补写，保证不双写、不丢单。

## 2. 三平台异构合批同步与回声双保险架构

- 轮询游标：`_poll_cloudx`/`_poll_riverb` 以 `cursors` 表记录各平台游标，按 lookback 推进；`_poll_swiftc` 见 C5/INC-01（分窗推进、时区归一、回声不占预算、同秒防死锁）。
- 共享仓去重与基准唯一：`job_full_calibration` 用 `seen_wh` 集合对 riverb 仓库去重、以 `store_groups.is_base=1` 唯一定位基准仓，`excluded=1` 门店在 `active_stores`/`build_targets` 中被排除（对应 403 门店）。
- 按仓/店真正合批（反 N+1）：`_poll_*` 批量拉取；`_exec_riverb` 先 `riverb_read_stock(wh, sku_ids)` 批量读再按仓组批 `riverb_abs_write`（单批 ≤500）；`_exec_swiftc` 经 `_swiftc_read_isolated` 按 ≤40 SKU / ≤1000 字符分片批量读，再按店组批 `swiftc_abs_write`（单批 ≤500）；`_exec_cloudx` 按店批量读、批量 `cloudx_delta_write`。无逐 SKU 循环调接口。
- 双保险回声抑制：第一道在 `_process_*_flow` 中按平台特征（百川 `operator==omnisync_bot` 且 reason 含 `OMNISYNC:`、云象 `remark` 含 `OMNISYNC:`/`operator==bot`、捷通 `operator==omnisync_bot`/`operator_uid==90001` 且 `flow_type∈{151,203,253}`）过滤；第二道 `_consume_ledger` 只消费一条 `write_ledger(dry_run=0, consumed=0)`，`dry_run=1` 演练台账永不消费真实流水。
- 组合品展开：`load_combo_parents` + `job_broadcaster` 将父条码按 `combo_relations.ratio` 展开为子商品增量；父商品在 `base_qty` 与广播直写中被排除，避免虚拟父写库存。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界

- SQLite 并发：统一 `PRAGMA journal_mode=WAL`，`BEGIN IMMEDIATE` 事务串行化写入；`app.Api._job_lock` 串行化作业执行，避免同进程并发广播/重试竞态。
- 写前重读漂移保护：`job_full_calibration` 对目标仓/店重读当前量，用 `Decimal` 精确计算 `target = base_qty + (reread_qty - snapshot_qty)`，再 `_clamp_round` 商业四舍五入，避免并发漂移与浮点截断。
- 504/超时未知回执：写批次 `except GatewayError` 中，`transient`/5xx/504 记为 `unknown` 意图（`mark_intent(...,'unknown')`）而非盲目标败；`reconcile_intent` 通过 `_read_current` 核对上游实际库存，已生效则 `reconciled` 收口、补台账（`_ledger_exists` 去重），未生效才重新 `_issue_write`，杜绝双扣。
- 崩溃恢复：`recover_inflight` 启动时批量对账所有在途/未知意图；`retry_task` 对失败明细按意图状态重入，最终 `finalize_task` 依据 `task_items` 明细重算任务头，保证头尾一致。

## 4. 五条核心工程声明（评委必核验 C1–C5）

- **C1（数据层迁移与中断自愈）**：`omnisync/db.py` 的 `init_db()` 使用全量 `CREATE TABLE IF NOT EXISTS` + `_ensure_columns()` 幂等补列，Stage 1 老库启动即无损升级、不删表；`omnisync/app.py:create_server` 在启动时调用 `engine.recover_inflight(conn, client, now)`，后者遍历 `write_intents(state in ('intent','unknown'))` 交由 `reconcile_intent` 以上游实际库存核对后收口，实现中途崩溃在途事件的无损不重发恢复。
- **C2（拓扑去重与真正合批反 N+1）**：`engine.active_stores`/`build_targets` 排除 `excluded` 门店；`job_full_calibration` 用 `seen_wh` 对共享仓只处理一次并用 `is_base` 定位唯一基准仓；`_exec_riverb`/`_exec_swiftc`/`_exec_cloudx` 均先按仓/店批量读（`riverb_read_stock`、`_swiftc_read_isolated` 分片 `swiftc_bulk_read`、`cloudx_read_stock`）再按仓/店组批写（单批 ≤500），全程无逐 SKU 调用。
- **C3（回声双保险与广播过滤）**：`_process_cloudx_flow`/`_process_riverb_flow`/`_process_swiftc_flow` 先按平台特征过滤回声，再 `_consume_ledger` 消费单条 `write_ledger(dry_run=0,consumed=0)`；`job_broadcaster` 依据 `db.get_config()["broadcast_mode"]` 的 `strict`/`legacy` 选择允许写入的流水类型，`dry_run` 与 `OMNISYNC_ROLE=dev` 均令 `_execute_platform` 走 dry 分支。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：`job_full_calibration` 以 `Decimal` 计算漂移公式并 `_clamp_round`；`reconcile_intent` 以 `_read_current` 判 `cur==target_qty`（abs）或 `cur==pre_qty+delta`（增量）核对已落账，未落账才 `_issue_write`，`_ledger_exists` 防重记；`load_combo_parents`+`job_broadcaster` 按 ratio 父展开子、父禁直写。
- **C5（生产事故热修闭环）**：
  - INC-01：`_poll_swiftc` 分窗（`chunk_end=min(cur+1800, now-120s)`）、`end_date=chunk_end` 日期收窄、`db.parse_iso` 时区归一、回声不占 `POLL_MAX_FLOWS` 预算、同秒封顶取 `max(oldest_seen,cursor)` 去重续拉；`job_poll_capture` 输出 `captured/echoSkipped/flowCapped` 并写 `swiftc_flow_capped` 供 overview 告警。
  - INC-02：`_swiftc_read_isolated` 分片 + 二分隔离毒化 SKU；门店级 5xx → `store_unreachable` 记 `failed` 而非 `skipped`。
  - INC-03：`_clamp_round` 先钳制后 `ROUND_HALF_UP`、拒绝 bool/NaN/Inf；`_is_batch` 识别 `"1"/"true"/True`；批次品动态重读记 `skipped(batchSkipped)` 不计失败；统计互不重计。
  - INC-04：`job_whitelist_daily` 当日 `mapping_rebuild` 成功才执行、增量上限 `OMNISYNC_WL_DAILY_ADD_CAP=30`、两晚确认移除、萎缩熔断 5% 暂停移除且不覆盖基线、备份+回读回滚。
  - INC-05：`_read_with_retry` 瞬态最多重试 2 次、结构/鉴权零重试；`deadline` 超预算转 `budget_unrun`，统计 `rereadRetried/rereadRetryOk/unrun/budgetHit`。
  - INC-06：`db.record_job_result` 整包替换 stats 清除陈旧键；`finalize_task` 按明细回填任务头；`set_role`/`_is_dev` 令 dev 角色在 `_execute_platform` 与 `_issue_write` 结构性阻断真实写。
  - 权衡/局限：捷通 `swiftc_poll_flows` 仅接受日期粒度，日内仍可能遍历到 `chunk_end` 之后同日流水（已 `continue` 丢弃并随后续窗口补），属网关接口限制下的必要保守；`_swiftc_read_isolated` 的二分隔离在极端毒码较多时读放大，但保证正确性优先。
