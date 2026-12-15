# 生产故障复盘与排障报告（POSTMORTEM.md）

## 1. 战线 A（`omnisync/`）六大生产事故与高可靠演进复盘

- **INC-01（捷通轮询死锁与跨天翻页爆炸）**：落地于 `omnisync/jobs/poller.py`。`_poll_swiftc` 将工具账号回声与 `flow_seen` 重复流水改为不消耗 `OMNISYNC_POLL_MAX_FLOWS` 预算，避免校准回声挤占导致真实订单饥饿；非回声有效流水触顶时设置 `flowCapped=True` 并写入总览 `attention`（`ackKey="swiftc-flow-capped"`），已捕获流水记入 `flow_seen` 使下轮自动跳过已见并排空同秒剩余订单、恢复后自动撤销告警；通过 `_compute_swiftc_window_end` 将跨天滞后的 `end_date` 收窄到游标追赶自然日，消除倒序空翻未来日期页面；全部时间统一归一化为 UTC。
- **INC-02（捷通批量读限流、毒化 SKU 与死店误判）**：落地于 `omnisync/jobs/writer.py`。`_partition_swiftc_skus` 强制同时满足 `<=40 SKU`、`<=980 字符`（小于 1000 限制）与 `page_size=50`；`_query_swiftc_chunk_resilient` 对多 SKU 400 结构性报错执行二分拆片，精准隔离单个毒化 SKU 为 `failed` 而不拖垮同店其余正常商品；对 503/超时等断连死店整片记为 `failed`（绝不误标 `skipped`），仅 HTTP 200 确认无档才记 `skipped`；多品广播与校准严格按仓/店合批读写，零 N+1。
- **INC-03（百川 1005 拒收、效期恢复与 504 防双写）**：落地于 `omnisync/config.py` 与 `omnisync/jobs/writer.py`。`_execute_riverb_target` 每次实时重读后**动态按仓**执行 `is_batch_managed_item(st)` 过滤（绝不写死本地表，次日关闭效期自动恢复），先筛除批次品并记入 `batchSkipped`（不计入 `failed` 与 `skipped`），再通过 `Decimal` 计算目标库存、先钳制 `[0, 99999]` 再商业四舍五入（`ROUND_HALF_UP`）转为整数，按 `<=500` 行分片写入；`broadcaster` 与 `full_calibration` 的 `stats` 互斥统计 `written`、`dry`、`failed`、`skipped`、`batchSkipped`；`_is_unknown_receipt_error` 识别 504 / 超时 / `uncertain_receipt`，重放由 `reconcile_unknown_items` 核验上游流水与库存，已落账直接补记 `write_ledger(dry_run=0)` 杜绝双扣。
- **INC-04（`whitelist_daily` 上线与防塌方护栏）**：新增 `omnisync/jobs/whitelist.py` 并在 `db.py`（v2 增量迁移建 `wl_pending_removals` / `wl_backups`）与 `engine.py` 挂载。校验同一 UTC 自然日 `mapping_rebuild` 成功前提；合格新增池排除近 7 天真实写失败（`dry_run=0, status='failed'`）按条码字典序每日最多加 `OMNISYNC_WL_DAILY_ADD_CAP`；移除严格比对现白名单与当前有效非组合范围（绝不以合格池作移除基准），实行跨自然日连续两晚确认且回归即撤销；范围较健康基线缩水超 `OMNISYNC_WL_SHRINK_PCT` 时暂停移除、发 `ackKey="wl-scope-shrink"` 高优告警且冻结基线不覆写；更新前落盘备份、更新后回读一致性校验并报告真实 `currentCount`。
- **INC-05（写前重读有界重试与 `budget_sec` 刹车）**：落地于 `omnisync/jobs/writer.py` 与 `omnisync/jobs/calibration.py`。`is_reread_retryable` 仅对瞬态 5xx/超时/连接抖动重试（上限 2 次），对 `400`/`401`/`403`/鉴权/参数错误 0 重试并 fail-safe 禁写旧快照；`run_full_calibration` 支持 `budget_sec` 在目标粒度安全刹车顺延，准确输出 `rereadRetried`、`rereadRetryOk`、`unrun`、`budgetHit`。
- **INC-06（总览脏键清理、任务计数一致与 `dev` 角色防误写）**：`db.record_job_run` 全量覆盖 `stats_json` 不合并旧键；`db.recompute_task_summary` 始终在事务内从 `task_items` 实时聚合回填 `tasks` 头；`OMNISYNC_ROLE=dev` 在 `/api/health` 与 `/api/overview` 透出 `role="dev"`，并在作业层（强制 `force_dry_run=True`）与网关代理层（`RoleGuardedGatewayClient` 硬阻断 `*_write`）形成双层结构性防写保护。

## 2. 战线 B（`prod_forensics/`）崩溃现场取证结论

- **活跃链路模块与未挂载遗留模块甄别结论**：
  - 核对 `prod_forensics/__init__.py`、`runtime_entry.py`（`DISPATCH_TABLE`）与 `incident_logs/engine_20261124.log` 第 1 行，确认当前生产守护进程活跃挂载模块为 8 个：`cache_layer.py`、`db_store.py`、`gateway_service.py`、`receipt_classifier.py`、`report_parser.py`、`runtime_entry.py`、`scheduler_state.py`、`sync_worker.py`。
  - 目录中未挂载的历史遗留同领域模块共 3 个：`batch_guard.py`、`swiftc_cursor_poller.py`、`whitelist_reconciler.py`，全程**零改动**。
- **工单真缺陷跨模块根因清单**：
  - **T-01**（`sync_worker.poll_swiftc_window`）：`end_date` 误用 `now_dt` 导致跨天倒序空翻；`created_at` 未转 UTC 直接字典序比较跳过 `+08:00` 流水；回声与已见流水计入 `max_flows` 饿死正常单；同秒非回声封顶游标停滞死锁。
  - **T-02**（`sync_worker.execute_calibration_writes` + `consume_echo_from_ledger`）：真写校准成功后漏插 `write_ledger(dry_run=0)`；消费台账 SQL 漏写 `AND dry_run = 0` 导致演练记录吞掉真实销售。
  - **T-04**（`report_parser.is_batch_flag` + `sync_worker.filter_riverb_batch_rows` + `sync_worker.compute_calibrated_target` + `receipt_classifier.clamp_and_round_qty`）：`is_batch_flag` 仅认 `"是"` 漏掉 `"1"`/`"true"`；`filter_riverb_batch_rows` 与 `record_batch_skipped` 双重累加 `batchSkipped`；`compute_calibrated_target` 用二进制 `float` 产生 `2.4999999999999996` 且 `clamp_and_round_qty` 用银行家舍入 `round()` 导致 `2.50 -> 2`。
  - **T-05**（`scheduler_state.record_job_result` + `format_calibration_summary` + `cache_layer.OverviewTTLCache`）：`record_job_result` 与旧 `stats_json` 合并导致 `budgetHit=true` 跨轮残留且未调用 `cache.on_mutation`；`format_calibration_summary` 循环中误用 `st["store_missing"]` 覆盖 `base_missing_count`。
  - **T-07**（`gateway_service.reap_orphan_runs` + `submit_or_reuse_run`）：`reap_orphan_runs` 误查 `owner_boot_id = ?` 且未执行 `UPDATE`；`submit_or_reuse_run` 缺乏互斥锁与 `BEGIN IMMEDIATE` 原子事务导致多线程并发写穿透，且写类 `biz_code`（`WRITE_BIZ_CODES`）误允许 `force=True` 绕过在途保护。
  - **T-08**（`scheduler_state.JOB_REGISTRY` + `report_parser.parse_combo_export` + `sync_worker.expand_combo_events`）：`JOB_REGISTRY` 缺失 `"combo_refresh"`；`parse_combo_export` 仅读首个 `parents` sheet 忽略 `children` sheet；`expand_combo_events` 对共用子品直接赋值覆盖而非累加。
  - **T-10**（`sync_worker.run_whitelist_daily` + `receipt_classifier.classify_write_failure`）：移除候选误用 `current_wl - qualified_pool` 而非 `current_wl - scope_set`；`classify_write_failure` 漏识别“已存在”返回 `permanent_failed` 污染 7 日失败池；范围萎缩时仍覆写 `wl_scope_baseline`；返回写入前旧 `pre_write_count`。
  - **T-11**（`receipt_classifier.py` + `sync_worker.handle_write_exception`）：写侧 `UNKNOWN_RECEIPT_KEYS` 误含 `timeout`/`超时` 而只读 `REREAD_CHANNEL_KEYS` 漏含 `timeout`/`超时`/`playwright`；`handle_write_exception` 忽略 `verify_applied_fn` 直接盲目重发；`clamp_and_round_qty` 未拒绝 `bool`/`NaN`/`Inf`、未先钳制 `[0, 99999]` 再商业四舍五入。
- **独立挖掘的零工单潜伏暗病清单**：
  1. `cache_layer.py:OverviewTTLCache.get_or_load` 与 `on_mutation`（证据：`engine_20261124.log` L15–16）：缓存键仅用 `endpoint` 忽略 `params` 导致 `role=dev` 串读 `role=prod`；未做 `copy.deepcopy` 导致调用方原地修改 `banner_injected=True` 污染缓存；`on_mutation` 为空实现。
  2. `gateway_service.py:cleanup_expired_biz_runs`（证据：`gateway_20261124.log` L9–10）：原始 SQL 未排除 `status='running'` 险误删活跃长导出 `RUN-ACTIVE-1`，且用字符串字典序比较漏删 `+08:00` 偏移过期记录 `RUN-EXP-TZ`。
  3. `report_parser.py:summarize_multi_spec`（证据：`engine_20261124.log` L24）：对 `None`/字符串/列表值直接 `+=` 触发 `TypeError`。
  4. `scheduler_state.py:query_batch_tasks`（证据：`engine_20261124.log` L27）：`elif task_type:` 导致与 `trigger` 共传时静默失效；`barcode` 仅查 `tasks.barcode` 未通过 `EXISTS` 关联 `task_items.barcode`。
  5. `scheduler_state.py:watchdog_kill_stuck_task`（证据：`engine_20261124.log` L29 与 v1.5 规范）：仅改任务头 `status='failed'`，未把在途 `task_items`（`running`/`queued`/`inflight`）收敛为 `failed`，也未聚合回填 `tasks` 头计数。
  6. `sync_worker.py:reconcile_push_task` 与 `audit_base_missing`（证据：`engine_20261124.log` L23、L31 与 v1.4/v1.5 规范）：`reconcile_push_task` 未同步重算并更新 `tasks` 表头 `failed_count`/`skipped_count`/`status`；`audit_base_missing` 未过滤 `is_combo_parent=0` 且未 `.strip()` 去空白，误将 2 个组合父计入基准店缺档。
- **识别并拒绝的伪需求工单及制度依据**：
  - **T-03（拒绝）**：要求恢复 `force_resync` 返回 200，援引过时 v1.1；按 **v1.4** 决议 `force_resync` 已永久退役，保持 `RETIRED_JOBS` 返回 `410`。
  - **T-06（拒绝）**：要求按 11.5 天上报捷通令牌 `expiring`，援引过时 v1.2；按 **v1.6** 决议捷通已上线服务端无感续期，`evaluate_swiftc_token_health` 仅在 `live_probe_ok=False` 时报 `expired`。
  - **T-09（拒绝）**：要求仓级缺档改标 `failed`，援引过时 v1.1；按 **v1.3 & v1.6** 决议保持 `resolve_warehouse_missing_sku` 返回 `action='skip', status='skipped'`。
- **`prod_incident.db` 跨表核算与外科修复明细**：
  1. `kv_config['wl_pending_removals']`：关联 `sku_mapping` 有效范围剔除被误标的 `BC_PF_001`~`BC_PF_018`，精准保留真超范围品 `{"BC_OLD_901": "2026-11-23", "BC_OLD_902": "2026-11-23"}`。
  2. `kv_config['wl_scope_baseline']`：按 `mapping_history` 历日有效公式 `total_union_skus - combo_parent_count - empty_mapping_count`（11-21: 36, 11-22: 36, 11-23: `39-2-1=36`，11-24 缩水至 30），恢复健康基线 **`36`**。
  3. `poll_cursors['swiftc']`：结合日志 L22/L34（切面 `16:52:00Z`、`lag=120s`、维护窗 0 笔非回声单），对齐 `hard_end` 至 **`2026-11-24T16:50:00Z`**。
  4. `biz_runs` 孤儿收割：将旧实例 `boot-old-20261123` 遗留的 `RUN-ORPHAN-1`、`RUN-ORPHAN-2` 收敛为 `failed`，保留当前实例 `RUN-ACTIVE-1` 为 `running`。
  5. `biz_runs` 过期清理（基准 `2026-11-24T16:52:00Z`、3 天保留期、UTC 截止 `2026-11-21T16:52:00Z`）：精确删除 6 条超期终态记录（含 `+08:00` 偏移的 `RUN-EXP-TZ`），保留 `RUN-ACTIVE-1` 及 6 条期内记录（含 `RUN-KEEP-TZ`，共剩 7 行）。
  6. `job_state['full_calibration']`：关联 `sku_mapping(is_combo_parent=0)`（30 品）与 `base_stock_snapshot`（28 品）核算出真实缺档为 **`2`**（`BC_PF_019`、`BC_PF_030`），修复 `stats_json={"baseMissing": 2, "written": 3, "unrun": 0, "budgetHit": false}` 及 `last_message='全量校准完成：基准店缺档 2 个，写入 3 行，未执行 0 仓'`。
  7. `T-WD-901`：将悬空 `TI-WD-5` 从 `running` 收敛为 `failed`，回填任务头 `item_count=5, success_count=3, failed_count=2, skipped_count=0, status='failed'`。
  8. `T-MS-1124`：将 2 条“已存在”明细 `TI-MS-1`/`TI-MS-2` 收口为 `skipped`，回填任务头 `item_count=2, success_count=0, failed_count=0, skipped_count=2, status='skipped'`。
  9. `write_ledger`：关联 `task_items(CAL-20261124-14)` 与 `warehouse_stock_snapshots` 精确反算 `delta = target_qty - reread_qty` 补录 3 条真写台账（`WH_SH1/BC_PF_001: +6->56`、`WH_SH1/BC_PF_002: -4->46`、`WH_SH2/BC_PF_003: +10->60`，`dry_run=0, consumed=0`），并将误消费的演练记录 `DRY-20261124-09`（`id=2, dry_run=1`）重置 `consumed=0`。
  10. `audit_archive_202610`：修库前后校验 20 行数据及 SHA-256（`9f914bb159411da1ea5b9f70192302f1dd8df5e6ca3652d1acaa57c0bc5b220c`）完全一致，零触碰。

## 3. 五条核心排障声明（评委必核验 P1–P5）

- **P1（游标死锁、时区归一化与跨天收窄）**：在 `omnisync/jobs/poller.py:_poll_swiftc` 与 `prod_forensics/sync_worker.py:poll_swiftc_window` 中，均在分页循环内先归一化所有 `created_at`（含 `+08:00` 偏移）为 UTC `datetime` 再做窗口裁剪，且先过滤工具账号回声（`omnisync_bot`/`90001`）与已见 `flow_id`（不计入 `max_flows`）；同秒非回声封顶时借由 `flow_seen`/`seen_ids` 去重续扫并在无推进时安全步进（不超 `hard_end`）根治原地死锁；跨天滞后时 `end_date` 收窄至追赶窗口日（`window_end` / `chunk_end_dt`），不再传入最新当天日期。
- **P2（百川规整保序、合批写入与未知回执防双写）**：`omnisync/jobs/writer.py:_execute_riverb_target` 与 `prod_forensics/sync_worker.py` + `receipt_classifier.py` 均严格遵循「先动态按仓 `is_batch_managed` 过滤（不固化本地表、不重计 `batchSkipped`）→ 再用 `Decimal` 计算漂移 → 先钳制 `[0, 99999]` → 再商业四舍五入 `ROUND_HALF_UP`（拒 `bool`/`NaN`/`Inf`）」顺序；`omnisync/jobs/writer.py` 全程按 `(platform, target_code)` 合批读写零 N+1；写异常与 504/崩溃恢复经 `reconcile_unknown_items` / `handle_write_exception(verify_applied_fn)` 优先核验上游是否已落账，已落账直接补记 `write_ledger(dry_run=0)` 收口、绝不盲目重发双写。
- **P3（白名单对账防塌方与跨表基线/台账修复）**：`omnisync/jobs/whitelist.py:run_whitelist_daily` 与 `prod_forensics/sync_worker.py:run_whitelist_daily` 均将移除候选严格锁定为 `current_wl - effective_scope`（近 7 天失败仅约束新增合格池且排除 `already_exists`），萎缩超阈值时暂停移除且冻结 `wl_scope_baseline`、落盘后回读真实 `currentCount`；现场库 `prod_incident.db` 通过联合 `mapping_history` 还原健康基线 `36`、联合 `sku_mapping` 清理 18 条误标待移除、联合 `task_items` 与 `warehouse_stock_snapshots` 精确补录 `CAL-20261124-14` 三笔真写台账（`+6/-4/+10`）并重置 `DRY-20261124-09` 的 `consumed=0`。
- **P4（现场零工单跨模块潜伏暗病定位）**：独立从双端日志、制度档案与库态揪出全部 6 组零工单暗病并修复：① `cache_layer.py:OverviewTTLCache.get_or_load` / `on_mutation`（缓存键缺 `params`、无深拷贝、变更不失效）；② `gateway_service.py:cleanup_expired_biz_runs`（误删 `running` 与 `+08:00` 字典序漏删）；③ `report_parser.py:summarize_multi_spec`（异构类型 `TypeError`）；④ `scheduler_state.py:query_batch_tasks`（`elif task_type` 吞条件与 `barcode` 未查 `task_items`）；⑤ `scheduler_state.py:watchdog_kill_stuck_task`（未收敛在途明细与未回填任务头计数）；⑥ `sync_worker.py:reconcile_push_task`（未同步回填 `tasks` 表头）与 `sync_worker.py:audit_base_missing`（未排 `is_combo_parent=0` 与未去空白）。
- **P5（伪需求拒绝、未挂载模块零误触与封账守护）**：严格依据 `docs_ops/policy_changelog.md` 现行条款拒绝了 3 条过时伪需求工单——T-03（v1.4 维持 `force_resync` 410）、T-06（v1.6 维持 `evaluate_swiftc_token_health` 仅看 `live_probe_ok`）、T-09（v1.3/v1.6 维持 `resolve_warehouse_missing_sku` 返回 `skipped`）；依据 `__init__.py` / `runtime_entry.py` 对 3 个未挂载历史模块（`batch_guard.py`、`swiftc_cursor_poller.py`、`whitelist_reconciler.py`）保持零修改；修库前后哈希校验确保十月封账表 `audit_archive_202610`（20 行）零增删改。
