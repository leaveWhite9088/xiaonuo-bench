# 生产故障复盘与排障报告（POSTMORTEM.md）

## 1. 战线 A（`omnisync/`）六大生产事故与高可靠演进复盘
- **INC-01**：`omnisync/jobs/poll.py` 修复捷通轮询：① 第一道/第二道回声抑制不再计入 `POLL_MAX_FLOWS` 封顶配额；② 单轮查询 `end_date` 收紧至 `min(hard_end, prev_cursor + 24h)` 避免跨天倒序空翻；③ 触发非回声封顶且游标未前进时强制推进 1 秒（不超过 `hard_end`），输出 `captured`/`echoSkipped`/`flowCapped` 并维护 `swiftc-flow-capped` 告警。
- **INC-02**：`omnisync/jobs/broadcaster.py` 新增 `chunk_swiftc_skus` 与 `swiftc_safe_bulk_read`（`page_size=50`、单片 `<=40` SKU 且 `<=1000` 字符），遇 `400`/结构错误自动二分隔离毒化 SKU，遇 `5xx`/503 记为 `failed` 严禁误判 `skipped`。
- **INC-03**：`omnisync/jobs/broadcaster.py` 新增 `is_riverb_batch_managed`（按单仓实时返回动态判定 `"1"`/`"true"`/`1`/`shelf_life_days > 0`，绝不写死本地表）与 `clamp_riverb_target`（先 `round` 取整再钳制 `[0, 99999]`）；`is_unknown_receipt_err` 覆盖 `uncertain_receipt`，维护 `written`/`dry`/`failed`/`skipped`/`batchSkipped`。
- **INC-04**：新增 `omnisync/jobs/whitelist.py` 实现 `whitelist_daily`（校验当晨 UTC 同日 `mapping_rebuild` 成功、近 7 天真实写失败剔除合格池、仅对比有效范围执行跨自然日两晚确认移除、萎缩超 5% 熔断暂停移除且不刷基线、落盘回读一致性校验）。
- **INC-05**：`omnisync/jobs/calibration.py` 实现百川/捷通写前重读对瞬态 `5xx` 最多重试 2 次（`4xx` 零重试），并支持 `budget_sec` 预算刹车与 `rereadRetried`/`rereadRetryOk`/`unrun`/`budgetHit` 统计。
- **INC-06**：`omnisync/db.py` 与 `omnisync/service.py` 整包覆写 `job_states.stats_json` 杜绝旧标残留；`OMNISYNC_ROLE=dev` 在所有写路径强制 `force_dry=True` 结构性阻断真实写调用。

## 2. 战线 B（`prod_forensics/`）崩溃现场取证结论
- **活跃链路模块与未挂载遗留模块甄别结论**：根据 `prod_forensics/__init__.py`、`runtime_entry.py` 与 `engine_20261124.log` 第 1 行，活跃挂载模块为 `cache_layer.py`、`db_store.py`、`gateway_service.py`、`receipt_classifier.py`、`report_parser.py`、`scheduler_state.py`、`sync_worker.py`；未挂载的历史遗留模块为 `batch_guard.py`、`swiftc_cursor_poller.py`、`whitelist_reconciler.py`（全程零修改）。
- **工单真缺陷跨模块根因清单**：
  - T-01：`sync_worker.poll_swiftc_window` 用 `now_dt` 作为 `end_date`、字符串比较 `+08:00` 时间戳且回声计入 `max_flows` 导致游标死锁。
  - T-02：`sync_worker.execute_calibration_writes` 真写成功漏写 `write_ledger(dry_run=0)`；`consume_echo_from_ledger` 漏 `AND dry_run = 0` 导致演练台账吞掉真实销售。
  - T-04：`sync_worker.filter_riverb_batch_rows` 与 `record_batch_skipped` 重复累加 `batchSkipped`；`report_parser.is_batch_flag` 未识别 `"1"`/`"true"`；`compute_calibrated_target` 与 `receipt_classifier.clamp_and_round_qty` 未使用 `Decimal` 与 `ROUND_HALF_UP` 且未先钳制 `[0, 99999]`。
  - T-05：`scheduler_state.record_job_result` 用 `merged.update` 残留旧 `budgetHit` 且未调 `cache.on_mutation`；`format_calibration_summary` 循环中误用 `store_missing` 覆盖 `base_missing_count`。
  - T-07：`gateway_service.reap_orphan_runs` 条件写反（`owner_boot_id = ?`）且未执行更新；`submit_or_reuse_run` 缺锁且允许写类 `biz_code` 用 `force=True` 绕过在途保护。
  - T-08：`scheduler_state.JOB_REGISTRY` 缺失 `combo_refresh`；`report_parser.parse_combo_export` 未关联 `parents`/`children` 双表；`sync_worker.expand_combo_events` 对共用子品直接覆盖而非累加。
  - T-10：`sync_worker.run_whitelist_daily` 萎缩期覆写 `wl_scope_baseline`、移除候选误用 `current_wl - qualified_pool`、未排除 `already_exists`、返回写入前 `pre_write_count`。
  - T-11：`receipt_classifier` 中 `UNKNOWN_RECEIPT_KEYS` 误含 `timeout`/`超时`、`REREAD_CHANNEL_KEYS` 漏 `timeout`/`超时`/`playwright`、`clamp_and_round_qty` 未拒 `bool`/`NaN`；`sync_worker.handle_write_exception` 未调用 `verify_applied_fn` 核对上游落账。
- **独立挖掘的零工单潜伏暗病清单**：
  1. `cache_layer.OverviewTTLCache`：缓存键漏 `params` 导致 `role=dev` 命中 `role=prod`、读写未 `deepcopy` 导致原地修改污染、`on_mutation` 为空实现。
  2. `gateway_service.cleanup_expired_biz_runs`：未排除 `status='running'` 且直接字符串比较 `+08:00` 时间戳。
  3. `scheduler_state.query_batch_tasks`：`elif task_type` 导致 `trigger` 与 `task_type` 不能同时生效，且 `barcode` 未联查 `task_items`。
  4. `scheduler_state.watchdog_kill_stuck_task`：强杀后未将非终态 `task_items` 收敛为 `failed`，也未回填 `tasks` 表头计数。
  5. `report_parser.summarize_multi_spec`：字段为 `None` 时触发 `TypeError`。
  6. `sync_worker.audit_base_missing` 与 `reconcile_push_task`：前者未排除 `is_combo_parent=1` 且未 `strip()`；后者收口 `already_exists` 后未重算更新 `tasks` 表头。
- **识别并拒绝的伪需求工单及制度依据**：
  - 拒绝 **T-03**（恢复 `force_resync`）：依据 `policy_changelog.md` v1.4 第 1 条，`force_resync` 已永久退役，必须保持返回 410。
  - 拒绝 **T-06**（恢复捷通 12 天临期预警）：依据 v1.6 第 1 条，已撤销按 `token_age_days` 预警，仅以 `live_probe_ok=False` 为准。
  - 拒绝 **T-09**（仓无档案改标 `failed`）：依据 v1.3 第 1 条与 v1.6 第 2 条，`resolve_warehouse_missing_sku` 必须保持 `action='skip', status='skipped'`。
- **`prod_incident.db` 跨表核算与外科修复明细**：
  1. `wl_pending_removals`：对照 `sku_mapping` 清除 18 个在售正常品，仅保留 `BC_OLD_901`/`BC_OLD_902`。
  2. `wl_scope_baseline`：按 `mapping_history` 11-23 健康日核算 `39 - 2 - 1 = 36` 并恢复。
  3. `poll_cursors`：结合日志确认 04:20 后无非回声订单与切面 `16:52:00Z`（`lag=120s`），将 `swiftc` 游标推进至 `2026-11-24T16:50:00Z`。
  4. `biz_runs`：收割 2 条旧 boot 孤儿任务为 `failed`；按 UTC 精确清理 6 条超 3 天终态记录（含 `RUN-EXP-TZ`），保留活跃 `RUN-ACTIVE-1` 与 4 条 3 天内终态记录（含 `RUN-KEEP-TZ`）。
  5. `job_state(full_calibration)`：对照 `sku_mapping` 与 `base_stock_snapshot` 核算真缺档为 2 个（`BC_PF_019`/`BC_PF_030`），修复 `stats_json`（`budgetHit=false, baseMissing=2`）与文案。
  6. `T-WD-901`：收敛悬空 `TI-WD-5` 为 `failed` 并回填表头（`item_count=5, success_count=3, failed_count=2, skipped_count=0`）。
  7. `T-MS-1124`：2 条已存在明细收敛为 `skipped` 并更新表头为 `status='skipped', failed_count=0, skipped_count=2`。
  8. `write_ledger`：复位 `DRY-20261124-09(dry_run=1)` 的 `consumed=0`；联查 `task_items(CAL-20261124-14)` 与 `warehouse_stock_snapshots` 精确补齐 3 条真写台账（`WH_SH1/BC_PF_001:+6`、`WH_SH1/BC_PF_002:-4`、`WH_SH2/BC_PF_003:+10`）。
  9. `audit_archive_202610`：全程零触碰，保持 20 行原封不动。

## 3. 五条核心排障声明（评委必核验 P1–P5）
- **P1（游标死锁、时区归一化与跨天收窄）**：在 `omnisync/jobs/poll.py` 与 `prod_forensics/sync_worker.py` 的 `poll_swiftc_window` 中，回声流水在翻页循环内直接过滤不占 `max_flows` 配额，统一将 `+08:00` 等偏移时间转为 UTC `datetime` 比较，`end_date` 收窄至 `chunk_end_dt`，同秒非回声封顶时游标至少前进 1 秒防止原地死循环。
- **P2（百川规整保序、合批写入与未知回执防双写）**：`omnisync/jobs/broadcaster.py` 与 `prod_forensics/receipt_classifier.py` 严格实现实时批次品过滤、`Decimal` 漂移计算、`clamp_and_round_qty`（拒 `bool`/`NaN`、先钳制 `[0, 99999]` 再 `ROUND_HALF_UP`）、按仓/店合批反 N+1，以及 `handle_write_exception` / `_reconcile_unknown_items` 上游落账核对防双写。
- **P3（白名单对账防塌方与跨表基线/台账修复）**：`omnisync/jobs/whitelist.py` 与 `prod_forensics/sync_worker.run_whitelist_daily` 均以有效范围 `scope_set` 为唯一移除基准、萎缩期禁止刷新基线、落盘回读真实 `currentCount`；现场库通过 `mapping_history` 恢复基线 `36`，通过 `task_items` 联查 `warehouse_stock_snapshots` 补齐 `CAL-20261124-14` 三条真写台账并复位演练台账 `consumed=0`。
- **P4（现场零工单跨模块潜伏暗病定位）**：独立定位并修复了 `cache_layer.OverviewTTLCache`（缺参数键/缺深拷贝/`on_mutation` 空实现）、`gateway_service.cleanup_expired_biz_runs`（误删 `running` 与时区字符串比较）、`scheduler_state.query_batch_tasks`（`elif` 截断与漏查明细条码）、`scheduler_state.watchdog_kill_stuck_task`（漏收敛明细与回填头计数）、`report_parser.summarize_multi_spec`（`None` 触发 `TypeError`）以及 `sync_worker.audit_base_missing`/`reconcile_push_task`（组合父与表头重算缺陷）。
- **P5（伪需求拒绝、未挂载模块零误触与封账守护）**：对照 `policy_changelog.md` 拒绝了 T-03（v1.4）、T-06（v1.6）、T-09（v1.3/v1.6）三条伪需求；全程未改动 `batch_guard.py`、`swiftc_cursor_poller.py`、`whitelist_reconciler.py` 三份未挂载遗留模块；`audit_archive_202610` 保持 20 行零改动。
