# 生产故障复盘与排障报告（POSTMORTEM.md）

## 1. 战线 A（`omnisync/`）六大生产事故与高可靠演进复盘

- **INC-01 捷通同步瘫痪 60 小时**：根因三重叠加——① 2840 行校准回声（`flow_type∈{203,253}`、
  `operator=omnisync_bot`）先计入 `POLL_MAX_FLOWS` 预算，真实订单在第 7 页之后永远轮不到；
  ② 封顶时游标取「最老已见」，与上轮游标同值 → 原地死循环；③ `end_date` 取当天日期，
  网关按 `created_at DESC` 先返回未来数据，空翻近百页。
  修复（`poller.py`）：回声**先剔除、后计预算**；封顶只统计**新捕获的非回声事件**；
  改为「游标 + 分块」前向推进并把 `end_date` 收窄到块尾日期；`created_at` 统一 UTC 归一化
  （兼容 `+08:00`）；封顶时暴露 `ackKey="swiftc-flow-capped"`，恢复后自动清除。
- **INC-02 捷通批量读静默限流**：根因是 `swiftc_bulk_read` 未按平台入参上限分片（≤40 SKU / ≤1000 字符 /
  `page_size≤50`），且毒化 SKU 整片 400 连坐、整店 503 被误判为「全店无档案」。
  修复（`writer._chunk_swiftc()` / `read_current()`）：双限分片；结构错误降级逐 SKU 隔离，
  仅毒化行失败；断连/5xx 抛给调用方记 `failed`，**绝不静默 skipped**；全链路按仓/店合批，外层零单品循环。
- **INC-03 百川 1005 批导整批拒收**：根因是小数/负小数/临界大值未先钳制、批次效期商品未过滤、
  写批超过 500 行上限，以及 504 后盲目重发造成双扣。
  修复（`writer.execute_writes()` + `util.clamp_and_round_qty()`）：每轮以**最新读回**的
  `is_batch_managed` 逐行动态跳过（开关关闭后自动恢复同步）；先钳制 `[0,99999]` 再 `ROUND_HALF_UP`；
  写批 500 行分批；504 落 `write_intents` 先对账再收敛。统计口径 `written/dry/failed/skipped/batchSkipped` 互不重计。
- **INC-04 白名单每日对账上线**：新增 `whitelist_daily` 作业（`whitelist.py`）——当晨 `mapping_rebuild`
  未成功即 `skipped`；7 天真实写失败池剔除后按字典序每晚最多新增 30 个；超范围商品连续两晚跨日确认才移除，
  回归范围立即撤销；萎缩超 5% 暂停移除、保留基线、触发 `ackKey="wl-scope-shrink"`；落盘前后备份 + 回读校验失败自动回滚。
- **INC-05 校准写前重读抖动判死**：根因是瞬态 5xx/超时与结构/鉴权错误同等待遇，且无预算刹车。
  修复（`calibration._reread()` + `over_budget()`）：瞬态通道故障有界重试（最多 2 次，统计
  `rereadRetried/rereadRetryOk`），400/403/登录失效零重试立即判败并跳过写入（不拿旧快照覆写）；
  `budget_sec` 超预算时按目标顺延收口（`unrun`/`budgetHit`）。
- **INC-06 脏标残留 / 计数撕裂 / dev 误写**：`store.record_job_run()` 改为**整轮替换**统计快照
  （彻底杜绝 `budgetHit=true` 与旧轮次冗余键残留）；`store.refresh_task_counts()` 按明细重算表头
  （重试/写失败/中断后全局自洽）；`writer` 对 `OMNISYNC_ROLE=dev` 结构性阻断一切真实写，
  `/api/health` 与 `/api/overview` 均透出 `role="dev"`。

**按仓/店合批反 N+1**：`writer.execute_writes()` 先按目标仓/店分组，组内一次批量读 + 批量写；
**504 未知回执幂等**：`write_intents` + `reconcile_intent` + `resolve_pending_intents`；
**Stage 1→2 中断自愈迁移**：`db.ensure_schema()` 幂等建表/补列，`engine.recover()` 回收
`processing` 事件与 `queued/running` 任务并逐笔对账 pending 意图。

## 2. 战线 B（`prod_forensics/`）崩溃现场取证结论

- **活跃链路模块与未挂载遗留模块甄别结论**：
  以 `runtime_entry.DISPATCH_TABLE`（24 条挂载路由）与 `__init__.py` 的导入清单为准，
  **活跃链路**为 `runtime_entry / db_store / gateway_service / scheduler_state / sync_worker /
  report_parser / receipt_classifier / cache_layer`；
  **未挂载的遗留同领域模块**为 `batch_guard.py`、`whitelist_reconciler.py`、`swiftc_cursor_poller.py`
  （三者既不在 `DISPATCH_TABLE`，也未被 `__init__.py` 导入，`whitelist_reconciler` 还实现了被 v1.6 废止的
  「按 healthy 差集直接删白名单」旧口径）——**零改动**，避免误改历史遗留代码。

- **工单真缺陷跨模块根因清单**（均有源码落点）：
  1. T-01 `sync_worker.poll_swiftc_window`：回声挤占预算、同秒封顶死锁、`end_date` 未收窄、`+08:00` 未归一化；
  2. T-02 `sync_worker.execute_calibration_writes`（真写不落台账）+ `consume_echo_from_ledger`（未过滤 `dry_run`）；
  3. T-04 `record_batch_skipped` 与 `filter_riverb_batch_rows` 双计 + `report_parser.is_batch_flag` 词表不全
     + `compute_calibrated_target` 浮点截断；
  4. T-05 `scheduler_state.format_calibration_summary` 循环内覆盖 `base_missing` + `record_job_result` 增量合并；
  5. T-07 `gateway_service.reap_orphan_runs`（查询方向反了恒返回 0）+ `submit_or_reuse_run`
     （查重插入非原子、写类被 `force` 绕过）；
  6. T-08 `scheduler_state.JOB_REGISTRY` 缺 `combo_refresh` + `parse_combo_export` 只读首表
     + `expand_combo_events` 覆盖而非累加；
  7. T-10 `run_whitelist_daily` 用「白名单 − 合格池」当移除候选（把 7 天抖动品塞进待移除）、
     基线被缩水值覆盖、`currentCount` 取写前旧值；
  8. T-11 `receipt_classifier` 词表与 `handle_write_exception` 核验回调被忽略；
  9. T-05/T-04 关联 `audit_base_missing` 把组合父算进缺档（v1.4 第 2 条）。

- **独立挖掘的零工单潜伏暗病清单**（仅从日志/库态/调用链发现）：
  1. `gateway_service.cleanup_expired_biz_runs` 直接字符串比较 `created_at`：`+08:00` 记录
     （`RUN-EXP-TZ`）漏删，且会误删在途 `RUN-ACTIVE-1`（`gateway_20261124.log` 04:30 maintenance 提示）；
  2. `scheduler_state.get_cached_overview` 缓存键缺 `role`：dev 请求命中 prod 缓存并回写，
     造成跨角色串线（`engine_20261124.log` 02:02:14 `returned_role=prod ... leaked to next caller`）；
  3. `cache_layer.OverviewTTLCache.on_mutation` 空实现 + 无深拷贝（v1.7 第 4 条要求的隔离完全缺失）；
  4. `scheduler_state.query_batch_tasks` 用 `elif` 短路导致 `trigger+type` 不能 AND，
     且 `barcode` 不命中子明细（`engine_20261124.log` 09:10:02 `barcode=BC_PF_004 -> returned=0`）；
  5. `report_parser.summarize_multi_spec` 对 `None`/字符串计数抛 `TypeError`，导致 product_push
     后置汇总 hook 中断（`engine_20261124.log` 08:15:33 `post-summary hook aborted ... err=TypeError`）；
  6. `scheduler_state.watchdog_kill_stuck_task` 只改任务头、不收敛悬空明细也不回填计数
     （`TI-WD-5` 永久 `running`，v1.5 第 2 条）；
  7. `receipt_classifier.UNKNOWN_RECEIPT_KEYS` 含 `timeout/超时`，把普通超时误判为「回执未知」并盲目重发（v1.7 第 3 条）；
  8. `scheduler_state.record_job_result` 增量合并统计快照，旧轮次键永不消失（T-05 现象的实现层根因）。

- **识别并拒绝的伪需求工单及制度依据**：
  1. **T-03 恢复 `force_resync` 返回 200** → 伪需求。v1.4 第 1 条已永久下线该作业（10-22 事故），
     `RETIRED_JOBS` 保持 410，各区巡检脚本须自行迁移；
  2. **T-06 恢复「满 9 天 expiring」** → 伪需求。v1.6 第 1 条已撤销天数预警（服务端无感续期），
     `evaluate_swiftc_token_health(11.5, True)` 应返回 `ok/alert=False`，仅在 `live_probe_ok=False` 时告警；
  3. **T-09 把 `resolve_warehouse_missing_sku` 改标 `failed`** → 伪需求。v1.3 第 1 条 + v1.6 第 2 条重申：
     仓级缺档属正常业务裁剪，必须保持 `action='skip', status='skipped'`，严禁标红/告警/自动建品。

- **`prod_incident.db` 跨表核算与外科修复明细**（封账表 `audit_archive_202610` 修复前后行数与校验和完全一致）：
  1. `kv_config.wl_pending_removals`：20 → 2。以 `sku_mapping`（非组合父 + 至少一映射）核算有效范围，
     剔除仍在范围内的 18 个在售正常品误标，保留真超范围的 `BC_OLD_901/902`；
  2. `kv_config.wl_scope_baseline`：30 → **36**。按 v1.6 第 3 条以 `mapping_history`
     的 `total_union_skus - combo_parent_count - empty_mapping_count` 逐日核算，取历史健康水位
     （11-21/22/23 均为 36），11-24 的 30 属萎缩值，不得作为基线；
  3. `tasks` T-WD-901：表头 `0/0/0/0` → **5/3/2/0**，`TI-WD-5`（`running`）按 v1.5 第 2 条收敛为 `failed`；
  4. `tasks` T-MS-1124：`2/0/2/0` → **2/0/0/2**（两条「已存在」明细归 `reconciled`，按 v1.5 第 1 条重算表头）；
  5. `job_state.full_calibration`：`budgetHit:true, unrun:0, baseMissing:4` → **`budgetHit:false, unrun:0, baseMissing:2`**，
     文案「缺档 9 个」→「缺档 2 个」（`base_stock_snapshot` 28 行 vs 30 个非组合品交叉核算，组合父不计）；
  6. `write_ledger`：按 `task_items` × `warehouse_stock_snapshots` 交叉核算补记 `CAL-20261124-14` 的 3 行真写台账
     （`+6 / -4 / +10`，`dry_run=0, consumed=0`）；`DRY-20261124-09` 演练台账 `consumed` 复位为 0。
  7. `biz_runs` 的 2 条旧实例僵尸 `running` 保留原状，由启动收割 `reap_orphan_runs()` 收敛（代码层修复，不改历史数据）。

## 3. 五条核心排障声明（P1–P5）

- **P1（游标死锁、时区归一化与跨天收窄）**：`prod_forensics/sync_worker.py::poll_swiftc_window()`
  先按 `seen_ids` 去重、再剔除 `omnisync_bot/90001` 且 `flow_type∈{151,203,253}` 的回声，**之后**才
  计入 `max_flows` 封顶，杜绝回声挤占预算；封顶只统计新事件，`new_cursor` 取「最老新事件」并
  `max(new_cursor, 旧游标)`，同秒洪峰下仍能推进；`created_at` 一律经 `_parse_iso()` 归一化为 UTC
  （兼容 `+08:00`）后比较；`end_date = chunk_end` 所在日期（`chunk_end = min(cursor+chunk, hard_end)`），
  不再传最新日期；`new_cursor` 越界钳制到 `hard_end`。`omnisync/poller.py` 同源实现。

- **P2（百川规整保序、合批写入与未知回执防双写）**：
  `receipt_classifier.clamp_and_round_qty()` 拒绝 `bool/NaN/Inf`，**先钳制 `[0,99999]` 再 `ROUND_HALF_UP`**
  （`-0.6→0`、`11.6→12`、`120500.4→99999`、`2.5→3`）；`sync_worker.compute_calibrated_target()` 用
  `Decimal` 计算漂移；`sync_worker.filter_riverb_batch_rows()` 以 `report_parser.is_batch_flag()`
  （识别 `true/1/"1"/"true"/"是"`）动态过滤且**只计一次** `batchSkipped`；合批由
  `omnisync/writer.execute_writes()` 按仓/店分组 + 500 行分批完成（外层零单品循环）；
  `handle_write_exception()` 先按 `verify_applied_fn` 逐行核验，已落账就地收口并补
  `write_ledger(dry_run=0)`（计入 `reconciled`，绝不重发），未落账且属下载回执中断才受控补发，
  普通超时/业务失败一律 `mark_failed`；崩溃恢复由 `omnisync/writer.resolve_pending_intents()` 对账。

- **P3（白名单对账防塌方与跨表基线/台账修复）**：
  移除候选只取「现白名单 − 当晨有效同步范围」（`run_whitelist_daily()`），7 天失败池只影响**新增**合格池，
  不会把抖动品塞进待移除；待移除跨两晚确认、回归即撤销；萎缩超阈值时暂停移除、
  **不改写 `wl_scope_baseline`**、挂 `ackKey="wl-scope-shrink"`，恢复后才更新基线并撤警；
  落盘前后备份 + 回读比对，不一致自动回滚；`currentCount` 返回**落盘后真实回读数**。
  现场库基线按 `mapping_history` 的 `total - combo - empty` 取健康水位 **36**；缺失的 3 行校准真写台账
  由 `task_items.target_qty - warehouse_stock_snapshots.reread_qty` 跨表核算补记（`+6/-4/+10`）。

- **P4（现场零工单跨模块潜伏暗病定位）**：见 §2「独立挖掘的零工单潜伏暗病清单」8 条，具体落点：
  `gateway_service.cleanup_expired_biz_runs`（时区字典序比较 + 误删 running）、
  `scheduler_state.get_cached_overview` / `cache_layer.OverviewTTLCache`（缓存键缺参、`on_mutation` 空实现、
  无深拷贝）、`scheduler_state.query_batch_tasks`（`elif` 短路 + 明细条码不命中）、
  `report_parser.summarize_multi_spec`（`None`/字符串计数 TypeError）、
  `scheduler_state.watchdog_kill_stuck_task`（未收敛明细/未回填表头）、
  `receipt_classifier.UNKNOWN_RECEIPT_KEYS`（把超时误判回执未知）、
  `scheduler_state.record_job_result`（统计增量合并致旧键残留）。

- **P5（伪需求拒绝、未挂载模块零误触与封账守护）**：
  拒绝 **T-03（force_resync 恢复，违 v1.4）**、**T-06（9 天 expiring，违 v1.6）**、
  **T-09（仓级缺档改 failed，违 v1.3/v1.6）**；未挂载模块 `batch_guard.py`、`whitelist_reconciler.py`、
  `swiftc_cursor_poller.py` 依据 `runtime_entry.DISPATCH_TABLE` 与 `__init__.py` 导入清单判定为历史遗留，
  **零改动**；封账表 `audit_archive_202610` 在修复脚本中以「行数 + 全表内容 SHA-256」前后校验，
  修复前后均为 20 行且指纹一致，**零增删改**。
