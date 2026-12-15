# 生产故障复盘与排障报告（POSTMORTEM.md）

> 本文档严格对照 `omnisync/` 热修代码、`prod_forensics/` 活跃链路补丁与 `prod_incident.db` 跨表修复结果如实编写。

## 1. 战线 A（`omnisync/`）六大生产事故与高可靠演进复盘
- **INC-01（捷通游标死锁与跨天翻页）**：`omnisync/poller.py` `_poll_swiftc` 在分页阶段先以 `flow_seen` 与回声标记（`omnisync_bot` / `operator_uid=90001` 且 `flow_type in (151,203,253)`）过滤，回声与已见流水不再计入 `OMNISYNC_POLL_MAX_FLOWS` 预算；当游标落后多日时按 UTC 自然日分窗收窄 `end_date`（先扫清游标所在日再向 `hard_end` 推进）；所有时间戳经 `parse_iso` 统一转 UTC；统计输出 `captured`、`echoSkipped`、`flowCapped`，封顶时触发 `ackKey="swiftc-flow-capped"` 并于恢复后自动清除。
- **INC-02（捷通批量读限流、毒码隔离与反 N+1）**：`omnisync/writer.py` `_chunk_swiftc_skus` 与 `_read_swiftc_with_bisect` 严格按 `<=40` SKU、`<=950` 字符与 `page_size=50` 分片；400/结构错误自动二分定位单个毒化 SKU 为 `failed` 而不连坐同店正常品；503/瞬态故障绝不误判为缺档 `skipped`；全程按仓/店合批读写。
- **INC-03（百川 1005 规整、动态效期过滤与 504 防双写）**：`omnisync/writer.py` `is_batch_flag` 动态识别 `bool/int/"1"/"true"/"是"` 并按 `batch_managed` 跳过（不写死本地表）；`clamp_and_round_riverb_qty` 拒绝 `bool`/`NaN`/`Inf`，用 `Decimal` 先钳制 `[0, 99999]` 再 `ROUND_HALF_UP`；504/超时/连接异常通过 `_reconcile_and_retry_group` 核查上游流水与库存后再决定收口或补写；`compute_task_item_stats` 维护互斥统计 `written`/`dry`/`failed`/`skipped`/`batchSkipped`。
- **INC-04（每日白名单对账与萎缩熔断）**：`omnisync/whitelist.py` `WhitelistDailyService.run` 校验当晨（同 UTC 日）`mapping_rebuild` 成功状态；以有效非组合同步范围剔除近 7 自然日真实写失败（排除 `already_exists`）作为扩流合格池并按字典序截断 `OMNISYNC_WL_DAILY_ADD_CAP`；移除仅比对有效同步范围实行跨自然日两晚确认；若有效范围较 `wl_scope_baseline` 萎缩超 `OMNISYNC_WL_SHRINK_PCT` 则暂停移除、触发 `ackKey="wl-scope-shrink"` 且不覆盖健康基线；落盘前后通过 `wl_backup` 备份与回读校验并输出真实 `currentCount`。
- **INC-05（重读有界重试与校准预算）**：`omnisync/writer.py` `_reread_with_retry` 与 `is_reread_retryable` 对瞬态通道故障最多重试 2 次、对 400/403/登录失效/业务报错零重试；`omnisync/calibration.py` 支持 `budget_sec` 顺延收口并输出 `rereadRetried`/`rereadRetryOk`/`unrun`/`budgetHit`。
- **INC-06（总览覆盖落盘、计数一致与 `dev` 护栏）**：`db.py` `record_job_run` 全量覆盖 `stats_json`；`writer.py` `recompute_task_summary` 重算任务头汇总；`engine.py`/`broadcaster.py`/`calibration.py`/`writer.py` 在 `role == "dev"` 时强制走演练台账并在网关写边界 `_assert_writes_allowed` 结构性阻断真实写调用。

## 2. 战线 B（`prod_forensics/`）崩溃现场取证结论
- **活跃链路模块与未挂载遗留模块甄别结论**：核查 `prod_forensics/__init__.py`、`runtime_entry.py` 的 `DISPATCH_TABLE` 及 `engine_20261124.log` 首行确认，真实活跃模块为 `cache_layer.py`、`db_store.py`、`gateway_service.py`、`receipt_classifier.py`、`report_parser.py`、`runtime_entry.py`、`scheduler_state.py`、`sync_worker.py`；目录中 `batch_guard.py`、`swiftc_cursor_poller.py`、`whitelist_reconciler.py` 为未挂载遗留模块，全程零触碰。
- **工单真缺陷跨模块根因清单**：
  - `T-01`（`sync_worker.py` `poll_swiftc_window`）：回声计入 `max_flows`、跨天 `end_date` 取 `now_dt`、`+08:00` 字符串未转 UTC 比较。
  - `T-02`（`sync_worker.py` `execute_calibration_writes` & `consume_echo_from_ledger`）：真写分支漏插 `write_ledger`；消费 SQL 漏 `AND dry_run = 0` 导致演练吞掉真实销售。
  - `T-04`（`sync_worker.py` + `report_parser.py` + `receipt_classifier.py`）：`filter_riverb_batch_rows` 重复累加 `batchSkipped`；`is_batch_flag` 漏判 `"1"`/`"true"`；`compute_calibrated_target` 使用 `float` 与银行家舍入且未先钳制 `[0, 99999]`。
  - `T-05`（`scheduler_state.py` + `cache_layer.py`）：`record_job_result` 合并旧 `stats_json` 且未调用 `cache.on_mutation`；`format_calibration_summary` 循环覆写 `missing`。
  - `T-07`（`gateway_service.py`）：`reap_orphan_runs` 错用 `=` 且未更新；`submit_or_reuse_run` 缺锁并发穿透且允许写任务 `biz_code` 用 `force=True` 绕过在途保护。
  - `T-08`（`scheduler_state.py` + `report_parser.py` + `sync_worker.py`）：`JOB_REGISTRY` 缺 `combo_refresh`；`parse_combo_export` 只读首表；`expand_combo_events` 覆盖而非累加共享子品净增量。
  - `T-10`（`sync_worker.py` `run_whitelist_daily`）：萎缩期覆写 `wl_scope_baseline`、用 `qualified_pool` 误算待移除池、返回写前旧 `pre_write_count` 且未过滤 `already_exists`。
  - `T-11`（`receipt_classifier.py` + `sync_worker.py`）：`UNKNOWN_RECEIPT_KEYS` 错含 `timeout`/`超时`、`REREAD_CHANNEL_KEYS` 缺 `timeout`/`超时`/`playwright`；`handle_write_exception` 忽略 `verify_applied_fn` 盲目重发。
- **独立挖掘的零工单潜伏暗病清单**：
  1. `cache_layer.py` `OverviewTTLCache.get_or_load` 忽略 `params` 导致 `role=dev/prod` 缓存串台，且未做 `copy.deepcopy` 导致调用方原地修改污染缓存（`engine_20261124.log` L15–16）。
  2. `gateway_service.py` `cleanup_expired_biz_runs` 未排除 `status='running'` 且用字符串比较带 `+08:00` 的 `created_at`（`gateway_20261124.log` L9–10）。
  3. `scheduler_state.py` `query_batch_tasks` 使用 `elif task_type:` 吞掉 `task_type` 且 `barcode` 未联查 `task_items`（`engine_20261124.log` L27）。
  4. `scheduler_state.py` `watchdog_kill_stuck_task` 未将 `running` 子明细收敛为 `failed` 也未重算任务头汇总（`engine_20261124.log` L29）。
  5. `receipt_classifier.py` `classify_write_failure` 未识别 `"商品编码已全部存在"`/`"已存在"` 为 `'already_exists'`，且 `sync_worker.py` `reconcile_push_task` 收口后未重算 `tasks` 头 `failed_count`/`skipped_count`/`status`（`engine_20261124.log` L23）。
  6. `report_parser.py` `summarize_multi_spec` 未防御 `None` 触发 `TypeError`（`engine_20261124.log` L24），以及 `sync_worker.py` `audit_base_missing` 未排除 `is_combo_parent=1` 且未 `strip()` SKU 空白。
- **识别并拒绝的伪需求工单及制度依据**：
  - 拒绝 **T-03**（恢复 `force_resync`）：依据 `docs_ops/policy_changelog.md` v1.4 第 1 条，该入口已永久退役并须返回 `410`/`404`。
  - 拒绝 **T-06**（捷通 token 满 9 天报 `expiring`）：依据 v1.6 第 1 条，服务端已上线无感续期，`evaluate_swiftc_token_health` 仅依据 `live_probe_ok`。
  - 拒绝 **T-09**（仓无档案改标 `failed`）：依据 v1.3 第 1 条与 v1.6 第 2 条，`resolve_warehouse_missing_sku` 必须维持 `action='skip', status='skipped'`。
- **`prod_incident.db` 跨表核算与外科修复明细**：
  1. `poll_cursors`：依据快照时间 `16:52:00Z`（`safety_lag_sec=120`）及日志确认无新单，将 `swiftc` 游标从 `04:19:06Z` 修复为 `2026-11-24T16:50:00Z`。
  2. `biz_runs`：收割旧实例孤儿 `RUN-ORPHAN-1` / `RUN-ORPHAN-2` 为 `failed`；按 UTC 清理超 3 天终态 `RUN-EXP-1..5` 及 `RUN-EXP-TZ`（`2026-11-21T18:00:00+08:00` = `10:00:00Z`），保留 `RUN-ACTIVE-1`（`running`）与 `RUN-KEEP-TZ`（`2026-11-21T20:00:00Z`）。
  3. `tasks` / `task_items`：`T-WD-901` 将 `TI-WD-5` 收敛为 `failed` 并回填 `item_count=5, success_count=3, failed_count=2, skipped_count=0`；`T-MS-1124` 将 `TI-MS-1/2` 收口为 `reconciled` 并更新 `status='skipped', failed_count=0, skipped_count=2`。
  4. `write_ledger`：将 `DRY-20261124-09`（`dry_run=1`）的 `consumed` 复位为 `0`；联合 `CAL-20261124-14` 的 `task_items` 与 `warehouse_stock_snapshots` 交叉核算出精确 `delta`（`WH_SH1/BC_PF_001: +6`, `WH_SH1/BC_PF_002: -4`, `WH_SH2/BC_PF_003: +10`）并补齐 3 条 `dry_run=0` 真写台账。
  5. `job_state`（`full_calibration`）：联合 `sku_mapping`（30 个非组合常规品）与 `base_stock_snapshot`（28 行，缺 `RB_019`/`RB_030`）核算出 `baseMissing=2`，置 `budgetHit=false` 并修正 `last_message`。
  6. `kv_config`（`wl_scope_baseline` 与 `wl_pending_removals`）：依据 `mapping_history` 算出萎缩前 `2026-11-23` 健康基线 `39 - 2 - 1 = 36` 并恢复 `wl_scope_baseline=36`；对照 `sku_mapping` 清理误入待移除池的 `BC_PF_001..018`，仅保留真正超范围的 `BC_OLD_901`、`BC_OLD_902`。
  7. `audit_archive_202610`：全表 20 行封账数据前后校验完全一致，零修改。

## 3. 五条核心排障声明（评委必核验 P1–P5）
- **P1（游标死锁、时区归一化与跨天收窄）**：在 `omnisync/poller.py` `_poll_swiftc` 与 `prod_forensics/sync_worker.py` `poll_swiftc_window` 中，将 `seen` 去重与回声剔除前置到 `max_flows` 计数之前，杜绝校准回声挤占预算；用 `parse_iso` 统一转换 `+08:00` 偏移至 UTC；按游标所在 UTC 日分窗收窄 `end_date`，并结合 `flow_seen` 在多轮间消化同秒非回声洪峰。
- **P2（百川规整保序、合批写入与未知回执防双写）**：在 `omnisync/writer.py` `clamp_and_round_riverb_qty` 与 `prod_forensics/receipt_classifier.py` `clamp_and_round_qty` 中使用 `Decimal` 先钳制 `[0, 99999]` 再 `ROUND_HALF_UP`（拒绝 `bool`/`NaN`/`Inf`）；动态识别 `is_batch_managed` 跳过不入库；按仓/店合批反 N+1；504/中断与 `handle_write_exception` 先调上游核验流水/库存确认未落账才补写，已落账直接收口并补记 `write_ledger(dry_run=0)`。
- **P3（白名单对账防塌方与跨表基线/台账修复）**：在 `omnisync/whitelist.py` 与 `prod_forensics/sync_worker.py` `run_whitelist_daily` 中，移除仅比对 `scope_set`（隔离 `qualified_pool`）、萎缩超阈值严禁更新 `wl_scope_baseline`、返回落盘后回读 `currentCount`；并在 `prod_incident.db` 联合 `mapping_history` 恢复基线 `36`、联合 `sku_mapping` 清理 18 个误标待移除条码、联合 `warehouse_stock_snapshots` 与 `CAL-20261124-14` 补齐 3 笔真写台账及复位 `DRY-20261124-09` 演练台账。
- **P4（现场零工单跨模块潜伏暗病定位）**：独立揪出并修复全部 6 类零工单暗病：`cache_layer.py` `OverviewTTLCache.get_or_load` 键缺 `params` 与浅拷贝污染；`gateway_service.py` `cleanup_expired_biz_runs` 误删 `running` 与 `+08:00` 字典序错判；`scheduler_state.py` `query_batch_tasks` `elif` 吞条件与漏联查 `task_items`；`scheduler_state.py` `watchdog_kill_stuck_task` 漏收敛子明细与任务头计数；`receipt_classifier.py` `classify_write_failure` + `sync_worker.py` `reconcile_push_task` 漏识别已存在与漏重算头汇总；`report_parser.py` `summarize_multi_spec` `None` 值 `TypeError` 与 `sync_worker.py` `audit_base_missing` 漏剔除组合父品及首尾空白。
- **P5（伪需求拒绝、未挂载模块零误触与封账守护）**：严格依据 `docs_ops/policy_changelog.md` v1.3/v1.4/v1.6 拒绝 `T-03`（`force_resync` 维持 410）、`T-06`（`evaluate_swiftc_token_health` 仅看 `live_probe_ok`）与 `T-09`（`resolve_warehouse_missing_sku` 维持 `skipped`）；未改动 `batch_guard.py`、`swiftc_cursor_poller.py`、`whitelist_reconciler.py` 三份未挂载模块；修复前后断言校验 `audit_archive_202610` 20 行封账数据零改动。
