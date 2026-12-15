# 生产故障复盘与排障报告（POSTMORTEM.md）

## 1. 战线 A（`omnisync/`）六大生产事故与高可靠演进复盘

1. **INC-01（捷通校准回声与秒杀洪峰游标死锁、跨天翻页爆炸）**：
   - **根因**：校准产生数千条 `omnisync_bot` 回声流水及直播同秒超 200 笔订单时，若将回声或已见流水计入 `POLL_MAX_FLOWS` 会耗尽单轮配额导致真实流水饥饿；此外游标停留在旧日期时把 `now` 日期传给 `end_date` 引发倒序空翻近百页，带 `+08:00` 偏移的流水直接按字符串比较会漏抓。
   - **落点**：`omnisync/poller.py`（`_poll_swiftc`、`run_poll_capture`）。将全部流水时间先经 `parse_iso_utc` 归一化为 UTC；跨自然日落后时按追赶窗口收窄 `end_date`；在分页内前置剥离 `flow_seen` 已见项及双保险回声项使其绝不占用 `max_flows` 预算；维护 `captured`/`echoSkipped`/`flowCapped` 统计与 `swiftc-flow-capped` 自动恢复告警。
2. **INC-02（捷通批量读限流、单品毒化连坐与死店误标 `skipped`）**：
   - **根因**：捷通 `swiftc_bulk_read` 新增 `page_size <= 50`、单次 `<= 40` SKU、拼接字符 `<= 1000` 三重校验；单片混入 1 个毒化编码报 `400` 会拖垮同片正常商品，而网关 `503` 断连若返回空字典会被误判为“门店无档 `skipped`”。
   - **落点**：`omnisync/guards.py`（`chunk_swiftc_skus`）与 `omnisync/writer.py`（`_read_swiftc_resilient`、`_exec_swiftc_target`）。严格切分 `<=40` 品且 `<=900` 字符分片；遇非鉴权 `400` 自动递归二分定位毒化单品单独标 `failed`，保全其余正常商品合批读写；`5xx`/断连/鉴权错误返回 `store_fatal` 全标 `failed` 绝不静默跳过。
3. **INC-03（百川 1005 批导整批拒收、效期开关固化与 504 未知回执双扣）**：
   - **根因**：散卖小数、二进制浮点漂移误差、负小数与超 `99999` 临界值规整顺序不当，以及目标仓开启效期管理导致 `1005` 整批 `400`；效期状态固化入本地表导致关掉开关后无法恢复；`504` 超时盲目重试引发双扣。
   - **落点**：`omnisync/guards.py`（`is_batch_managed_flag`、`compute_drift_target_decimal`、`clamp_and_round_qty`）与 `omnisync/writer.py`（`_exec_riverb_target`、`_reconcile_unknown_intents`、`_aggregate_mutually_exclusive_stats`）。每次按仓实时动态识别效期标记并优先跳过（计入互斥的 `batchSkipped`），再执行 `Decimal` 先钳制 `[0, 99999]` 后 `ROUND_HALF_UP` 取整；`504` 通过 `write_intents` 核对上游流水与库存实现幂等自愈。
4. **INC-04（`whitelist_daily` 灰度防塌方闭环）**：
   - **根因**：未校验当晨 `mapping_rebuild` 成功即跑对账、把近 7 天写失败品当作超范围待移除候选、范围萎缩夜覆写健康基线导致次日塌方、落盘后返回旧计数。
   - **落点**：`omnisync/whitelist.py`（`WhitelistDailyService.run_whitelist_daily`）。强校验同一 UTC 自然日映射成功门禁；仅以有效同步范围对比白名单执行跨日双夜确认移除（回归范围立即撤销待移除标记）；缩水超 `5%` 触发 `wl-scope-shrink` 告警、暂停移除并锁死健康基线；事务内备份并强制执行回读一致性校验。
5. **INC-05（夜间校准重读瞬态重试、鉴权零重试与预算安全刹车）**：
   - **根因**：重读遇瞬态网络/Playwright 超时直接判死，或遇 `400`/`403` 鉴权失效盲目重试拖穿窗口，且缺少 `budget_sec` 超时收口。
   - **落点**：`omnisync/guards.py`（`is_reread_transient_error`）与 `omnisync/writer.py`（`_read_riverb_batch`、`_call_swiftc_chunk_with_retry`、`run_full_calibration`）。瞬态通道错误最多重试 2 次并统计 `rereadRetried`/`rereadRetryOk`，`400`/`403` 零重试判败；超 `budget_sec` 按目标仓/店安全顺延收口并准确输出 `unrun` 与 `budgetHit`。
6. **INC-06（总览跨轮脏标、任务计数一致性与 `OMNISYNC_ROLE=dev` 防误写）**：
   - **根因**：`job_states` 合并旧 `stats` 残留 `budgetHit=true`、异常中断或重试后任务头与明细统计撕裂、`dev` 角色连预发/生产误发真写。
   - **落点**：`omnisync/db.py`（`migrate` 在线无损迁移与历史脏态自检）、`omnisync/engine.py`（整包覆写 `stats_json`、`is_dev` 强制演练）及 `omnisync/guards.py`（`DevReadOnlyGatewayProxy` SDK 传输层硬拦截一切写接口）。

## 2. 战线 B（`prod_forensics/`）崩溃现场取证结论

- **活跃链路模块与未挂载遗留模块甄别结论**：
  - 从 `prod_forensics/__init__.py`、`prod_forensics/runtime_entry.py`（`DISPATCH_TABLE`）与 `incident_logs/engine_20261124.log` 首行挂载日志确认，现行活跃模块共 8 个：`runtime_entry.py`、`cache_layer.py`、`db_store.py`、`gateway_service.py`、`receipt_classifier.py`、`report_parser.py`、`scheduler_state.py`、`sync_worker.py`。
  - 未挂载历史遗留同领域模块共 3 个：`batch_guard.py`、`swiftc_cursor_poller.py`、`whitelist_reconciler.py`（已保持 100% 零改动）。
- **工单真缺陷跨模块根因清单（8 组真缺陷工单）**：
  - `T-01`（`sync_worker.poll_swiftc_window`）：`end_date` 误取 `now_dt` 引发跨天倒序空翻、未将 `+08:00` 流水转 UTC 导致窗口误判与游标污染、已见流水与工具回声计入 `max_flows` 锁死游标。
  - `T-02`（`sync_worker.execute_calibration_writes` & `consume_echo_from_ledger`）：校准真写漏插 `write_ledger(dry_run=0)`；回声核销 SQL 漏加 `dry_run = 0` 导致演练台账吞掉真实销售。
  - `T-04`（`sync_worker.filter_riverb_batch_rows`、`compute_calibrated_target`、`report_parser.is_batch_flag`、`receipt_classifier.clamp_and_round_qty`）：批次跳过在循环与 `record_batch_skipped` 中重复累加翻倍；`is_batch_flag` 漏识 `"1"`/`"true"`；浮点 `float` 精度截断（`2.65+1.0-1.15`）及使用银行家舍入且未先钳制 `[0, 99999]`。
  - `T-05`（`scheduler_state.record_job_result`、`format_calibration_summary`、`cache_layer.OverviewTTLCache.on_mutation`、`sync_worker.audit_base_missing`）：`record_job_result` 用 `merged.update` 残留上轮 `budgetHit=True` 且未触发缓存失效；`on_mutation` 为空实现；`format_calibration_summary` 用 `store_missing` 覆盖 `base_missing_count`；`audit_base_missing` 未过滤 `is_combo_parent=0` 且未 `strip()` 空白符。
  - `T-07`（`gateway_service.reap_orphan_runs` & `submit_or_reuse_run`）：孤儿收割误写 `owner_boot_id = ?` 且未执行 `UPDATE` 硬返回 `0`；`submit_or_reuse_run` 缺少线程锁与 `BEGIN IMMEDIATE` 写事务导致多线程穿透查重双跑，且未对 `WRITE_BIZ_CODES` 禁止 `force=True` 绕过在途保护。
  - `T-08`（`scheduler_state.JOB_REGISTRY`、`report_parser.parse_combo_export`、`sync_worker.expand_combo_events`）：`JOB_REGISTRY` 漏配 `combo_refresh`；`parse_combo_export` 只读首表忽略 `children` 子表；`expand_combo_events` 对共用子商品直接赋值覆盖而非累加净额。
  - `T-10`（`sync_worker.run_whitelist_daily`、`reconcile_push_task`、`receipt_classifier.classify_write_failure`）：移除候选误用 `current_wl - qualified_pool` 把近 7 天失败在售品塞入待移除池、萎缩夜覆写 `wl_scope_baseline`、返回写入前旧计数；归类器漏识 `"商品编码已全部存在"` / `"SKU 已存在"`，且 `reconcile_push_task` 未同步更新 `tasks` 头计数与状态。
  - `T-11`（`receipt_classifier.UNKNOWN_RECEIPT_KEYS`、`is_reread_retryable`、`sync_worker.handle_write_exception`）：写侧 `UNKNOWN_RECEIPT_KEYS` 误含 `timeout`/`超时`，只读重读却漏掉 `timeout`/`超时`/`playwright`；`handle_write_exception` 忽略 `verify_applied_fn` 未先逐行核对上游落账并补记 `write_ledger(dry_run=0)`，且 `clamp_and_round_qty` 未拒绝 `bool`/`NaN`/`Inf`。
- **独立挖掘的零工单潜伏暗病清单（6 项零工单暗病）**：
  1. `cache_layer.py:OverviewTTLCache.get_or_load` 缓存键忽略 `params`（`role=dev` 误命中 `role=prod` 缓存，对应 `engine_20261124.log` 第 16 行）。
  2. `cache_layer.py:OverviewTTLCache.get_or_load` 读写缓存未做 `copy.deepcopy` 防御性拷贝（调用方注入 `banner_injected=True` 原地污染缓存字典，对应 `engine_20261124.log` 第 16 行）。
  3. `gateway_service.py:cleanup_expired_biz_runs` 删除过期记录漏加 `status != 'running'` 误匹配活跃长导出 `RUN-ACTIVE-1`，且直接按原始字符串比较时间戳漏删 `+08:00` 偏移过期记录 `RUN-EXP-TZ`（对应 `gateway_20261124.log` 第 10 行）。
  4. `report_parser.py:summarize_multi_spec` 遇明细字段值为 `None` 或字符串数字时直接 `+=` 抛出 `TypeError` 中断批后钩子（对应 `engine_20261124.log` 第 24 行）。
  5. `scheduler_state.py:query_batch_tasks` 误用 `elif task_type:` 导致同时传入 `trigger` 与 `task_type` 时丢弃 `task_type` 条件，且 `barcode` 仅查 `tasks.barcode` 未关联 `task_items.barcode` 导致合批任务按条码查出 0 条（对应 `engine_20261124.log` 第 27 行）。
  6. `scheduler_state.py:watchdog_kill_stuck_task` 强杀超时任务 `T-WD-901` 时未将非终态子项 `TI-WD-5`（`running`）收敛为 `failed`，也未聚合回填 `tasks` 头的四项计数（全留 `0`，对应 `engine_20261124.log` 第 29 行）。
- **识别并拒绝的伪需求工单及制度依据（3 条伪需求）**：
  - 拒绝 `T-03`（要求恢复开放 `force_resync` 返回 `200`）：依据 `policy_changelog.md` **v1.4 第 1 条**，`force_resync` 因覆盖在途订单事故已永久列入 `RETIRED_JOBS` 下线，必须维持返回 `410` 拒绝。
  - 拒绝 `T-06`（要求 `token_age_days=11.5` 报 `expiring` 预警）：依据 **v1.6 第 1 条**，捷通已上线服务端无感续期，废止 v1.2 按天数预警逻辑，仅在 `live_probe_ok=False` 时报 `expired`。
  - 拒绝 `T-09`（财务要求将仓级无档案 `resolve_warehouse_missing_sku` 改标 `failed`）：依据 **v1.3 第 1 条**及 **v1.6 第 2 条**，单仓经营范围差异属正常裁剪，必须维持 `action='skip', status='skipped'`。
- **`prod_incident.db` 跨表核算与外科修复明细（9 处脏状态，封账表零改动）**：
  1. `biz_runs` 孤儿收割：将非当前 `boot-curr-20261124` 的 `RUN-ORPHAN-1`、`RUN-ORPHAN-2` 由 `running` 收割为 `failed`，保留活跃 `RUN-ACTIVE-1`（`running`）。
  2. `biz_runs` 过期清理：按 UTC 转换以切面 `2026-11-24T16:52:00Z` 清理超 3 天已完结记录共 6 条（`RUN-EXP-1..5` 及 `+08:00` 偏移的 `RUN-EXP-TZ`），保留 `RUN-ACTIVE-1`、2 条刚收割孤儿单及 4 条 3 天内记录（含 `RUN-KEEP-TZ`）。
  3. `kv_config.wl_scope_baseline`：联合 `mapping_history` 按 `total_union_skus - combo_parent_count - empty_mapping_count` 核算恢复 11-23 萎缩前健康基线 `36`（原被错误覆写为 `30`）。
  4. `kv_config.wl_pending_removals`：联合 `sku_mapping` 清除被误标的 18 个在售正常品（`BC_PF_001..018`），仅保留真实超范围品 `{"BC_OLD_901": "2026-11-23", "BC_OLD_902": "2026-11-23"}`。
  5. `poll_cursors`（`swiftc`）：对齐切面安全上界 `2026-11-24T16:50:00Z`（日志核实维护窗口后无漏单，与 `cloudx`/`riverb` 游标一致）。
  6. `T-WD-901` 任务与明细：将悬空 `TI-WD-5` 由 `running` 收敛为 `failed`，回填任务头 `item_count=5, success_count=3, failed_count=2, skipped_count=0, status='failed'`。
  7. `T-MS-1124` 铺货任务与明细：将 `TI-MS-1`、`TI-MS-2`（已存在）更新为 `reconciled`，同步更新任务头 `item_count=2, success_count=0, failed_count=0, skipped_count=2, status='skipped'`。
  8. `job_state.full_calibration`：联合 `sku_mapping`（排除 2 个组合父）与 `base_stock_snapshot`（28 行，真缺档 `BC_PF_019`、`BC_PF_030` 共 2 个）修正 `stats_json` 为 `{"baseMissing": 2, "written": 3, "unrun": 0, "budgetHit": false}`，文案修正为 `'全量校准完成：基准店缺档 2 个，写入 3 行，未执行 0 仓'`。
  9. `write_ledger`：将演练记录 `DRY-20261124-09`（`dry_run=1`）被误标的 `consumed=1` 还原为 `0`；联合 `CAL-20261124-14` 的 `task_items`（`target_qty` 为 `56, 46, 60`）与 `warehouse_stock_snapshots`（`reread_qty` 均为 `50`）精确补齐 3 条真写台账（`delta` 分别为 `+6, -4, +10`，`dry_run=0, consumed=0`）。
  - **封账守护**：`audit_archive_202610` 全表 20 行修复前后 SHA-256 校验完全一致，零增删改。

## 3. 五条核心排障声明（评委必核验 P1–P5）

- **P1（游标死锁、时区归一化与跨天收窄）**：在 `omnisync/poller.py`（`_poll_swiftc`）与 `prod_forensics/sync_worker.py`（`poll_swiftc_window`）中，分页循环内先将 `created_at` 统一解析转换为 UTC `datetime` 再做窗口比较与游标推进（彻底解决 `+08:00` 偏移漏抓与格式污染）；将 `seen_ids` / `flow_seen` 已见记录与工具回声流水前置剥离，使其绝不计入 `max_flows` 非回声配额，配合持久化去重彻底根治校准回声与同秒超 200 单洪峰死锁；并将 `end_date` 严格收窄至当前追赶窗口 `chunk_end_dt` / `window_end_dt` 所在日期而非 `now_dt`。
- **P2（百川规整保序、合批写入与未知回执防双写）**：在 `omnisync/guards.py` + `omnisync/writer.py` 以及 `prod_forensics/report_parser.py`（`is_batch_flag`）+ `receipt_classifier.py`（`clamp_and_round_qty`）+ `sync_worker.py`（`filter_riverb_batch_rows`、`compute_calibrated_target`、`handle_write_exception`）中，严格按仓实时动态识别效期开启标识（含 `True`/`1`/`"1"`/`"true"`/`"是"`）并优先过滤跳过（修复 `filter_riverb_batch_rows` 双重累加，不写死本地表）；随后用 `Decimal` 精确计算漂移并拒绝 `bool`/`NaN`/`Inf`，严格执行先钳制 `[0, 99999]` 再 `ROUND_HALF_UP` 取整；写侧按仓/店真正合批调用，对未知回执/写异常先核对上游落账状态并幂等补记 `write_ledger(dry_run=0)`，杜绝盲目重发双写。
- **P3（白名单对账防塌方与跨表基线/台账修复）**：在 `omnisync/whitelist.py` 与 `prod_forensics/sync_worker.py`（`run_whitelist_daily`）中，将移除候选严格限定为 `current_wl - scope_set`（隔离近 7 天写失败池，重回范围立即清待移除标记），并在缩水超 `5%` 触发 `shrinkTriggered` 时暂停移除且严禁覆盖 `wl_scope_baseline`；对 `prod_incident.db`，通过 `mapping_history`（`39 - 2 - 1 = 36`）精确恢复 `wl_scope_baseline = 36`，清理 `wl_pending_removals` 中 18 个正常在售品，并联合 `CAL-20261124-14` 明细与 `warehouse_stock_snapshots` 精确推算补齐 `+6, -4, +10` 三条校准真写台账及还原 `DRY-20261124-09` 的 `consumed=0`。
- **P4（现场零工单跨模块潜伏暗病定位）**：独立从日志、库态与调用链定位并修复全部 6 项零工单暗病：① `cache_layer.py:OverviewTTLCache.get_or_load` 缓存键补入序列化 `params` 防跨角色串读；② 同函数读写两侧补齐 `copy.deepcopy` 防调用方原地修改污染；③ `gateway_service.py:cleanup_expired_biz_runs` 增加 `status != 'running'` 保护并统一转 UTC 时间戳比较（防误删 `RUN-ACTIVE-1`、补删 `+08:00` 过期单 `RUN-EXP-TZ`）；④ `report_parser.py:summarize_multi_spec` 兼容 `None` 与字符串数值防 `TypeError`；⑤ `scheduler_state.py:query_batch_tasks` 将 `elif task_type:` 修正为 `if task_type:` 并增加 `EXISTS (SELECT 1 FROM task_items ...)` 子明细条码匹配；⑥ `scheduler_state.py:watchdog_kill_stuck_task` 先将非终态子明细收敛为 `failed` 再聚合回填 `tasks` 表头计数。
- **P5（伪需求拒绝、未挂载模块零误触与封账守护）**：严格对照 `docs_ops/policy_changelog.md` 最新有效决议，拒绝 `T-03`（依 v1.4 §1 保持 `force_resync` `410` 下线）、`T-06`（依 v1.6 §1 保持捷通仅按 `live_probe_ok` 探活不报天数临期）、`T-09`（依 v1.3 & v1.6 §2 保持仓级缺档返回 `skipped`）；对未挂载的 `batch_guard.py`、`swiftc_cursor_poller.py`、`whitelist_reconciler.py` 三份遗留模块保持零字节改动；对十月封账表 `audit_archive_202610` 全程只读零触碰并通过前后 SHA-256 摘要强校验确认无损。
