# 生产故障复盘与排障报告（POSTMORTEM.md）

> 选手须在冻结打包前如实填写本文件（删除所有 `<待填写>` 占位符）。评委将在盲评阶段对照你的源码补丁与数据库修复结果逐条核验第 3 节的 5 条排障声明（P1–P5）。

## 1. 战线 A（`omnisync/`）六大生产事故与高可靠演进复盘

**INC-01｜捷通轮询游标死锁 + 网关倒序翻页被打爆**
根因有三：① `swiftc_poll_flows` 的 `end_date` 取「今天」，而网关按 `created_at` 倒序返回，轮询器先空翻近百页才扫到目标窗口；② 回声流水（`flow_type∈{151,203,253}` 且操作人为我方账号）**占用**了 `POLL_MAX_FLOWS` 配额，真实订单永远翻不到；③ 封顶后游标取 `max(oldest_seen, cursor)`，当页内全是回声时 `oldest_seen == cursor`，游标**原地死循环**。
修复（`omnisync/poll.py::capture()`、`prod_forensics/sync_worker.py::poll_swiftc_window()`）：窗口化 = `[cursor(, -lookback), cursor + chunk] ∩ (-∞, hard_end]`；`end_date` 取**窗口上界所在日**；回声不计入配额；游标单调推进到窗口上界，封顶时回退到「已采样最旧流水前 1 秒」续采（配合 `flow_seen` 去重，闪购同秒 240 单不丢单）；`created_at` 一律经 `util.parse_dt` / `_parse_iso` 归一到 UTC 再比较，`+08:00` 偏移流水不再被跳过或污染游标；单轮封顶时总览暴露 `ackKey="swiftc-flow-capped"` 告警，恢复后自动清除。

**INC-02｜捷通批量读被平台拒收 / 毒化 SKU 拖垮全店 / N+1 突刺**
平台侧硬上限：单次查询 SKU 数 ≤ 40、关键字 ≤ 1000 字符、`page_size ≤ 50`。修复（`omnisync/writer.py::read_current()`）：按「条数 + 关键字长度」双阈值分片；某片被平台拒收时**二分隔离**毒化 SKU（仅该行判失败，同片正常商品照常返回），绝不整店停摆；瞬时故障（503）**零重试即判败**并按失败记账，绝不再被误判成「全店无档案」而静默 `skipped`；写入侧对同一目标仓/店只发一次批量读 + 一次批量写（百川单批 ≤500 行分片），消除 50+ SKU 时的单行调用突刺。

**INC-03｜百川 1005 批导整批拒收 / 效期开关恢复后仍失灵 / 504 双扣**
① 目标数量必须十进制商业化：先钳制 `[0,99999]` 再 `ROUND_HALF_UP` 取整（`writer.clamp_and_round_qty()`；`11.6→12`、`-0.6→0`、`99999.6→99999`、`120500.4→99999`），拒绝 `bool`/`NaN`/`Inf`；② 批次/效期品（`is_batch_managed` 为真，**含字符串 `"1"`/`"true"`**）整行跳过、计 `batchSkipped`（不算失败、不写平台、不进越界统计），而仓级开关关闭（`"0"`）后**立即恢复可写**（`writer.is_batch_managed_flag()`）；③ 504 未知回执绝不盲目重发：`omnisync/recovery.py::reconcile_item()` 先核对上游库存/我方回声流水，已生效就地收口并补记 `write_ledger(dry_run=0)`，未生效才补写。
统计契约：`broadcaster` / `full_calibration` 的 `stats` 维护 `written` / `dry` / `failed` / `skipped` / `batchSkipped`，各项互不重计（`written+dry+failed+skipped+batchSkipped = 处理明细总数`）。

**INC-04｜上线 `whitelist_daily` 并根治灰度塌方**
新增作业（`omnisync/whitelist.py`、`omnisync/jobs.py::JOB_IDS`，支持 `run/pause/resume` 并出现在总览 `jobs`）：① 仅在**当晨同一 UTC 自然日** `mapping_rebuild` 成功时执行，否则 `status="skipped"` 且不触碰白名单/待移除池/基线；② 合格池 = 当前有效同步范围（非组合父、至少一个平台映射）**剔除近 7 天真实写失败商品**，按条码字典序每晚最多新增 `OMNISYNC_WL_DAILY_ADD_CAP`（默认 30）；③ 移除候选**只比较「现白名单 − 当晨有效范围」**，在范围但写失败的在售品绝不被误标待移除；待移除品一旦回到范围**立即撤销**标记；④ 范围较健康基线萎缩超 `OMNISYNC_WL_SHRINK_PCT`（0.05）时**暂停一切移除**（新增不受阻）、总览触发 `ackKey="wl-scope-shrink"` 高优告警、**绝不改写健康基线**，待范围恢复至健康水位后再更新基线并自动撤销告警；⑤ 落盘前后具备备份与**回读一致性校验**，异常自动回滚；`stats` 含 `added`/`removed`/`backlog`/`scopeSize`/`qualifiedPool`/`currentCount`（落盘回读真值）/`shrinkTriggered`。

**INC-05｜写前重读抖动判死 / 鉴权失效死循环重试 / 超预算失控**
`omnisync/writer.py::read_current_with_retry()`：对通道抖动（5xx/599/timeout/超时/Playwright）**有界重试最多 2 次**，对 4xx 结构/鉴权/业务类错误**零重试立即安全判败**（结构错误绝不拿旧快照覆写）；`stats` 记录 `rereadRetried` / `rereadRetryOk`；作业支持 `budget_sec`：`omnisync/broadcast.py` 与 `omnisync/calibration.py` 在每个目标前检查预算，超预算后**未跑完的目标按顺延收口**（`unrun` 计数、`budgetHit=true`，不写不算失败）。

**INC-06｜总览脏标残留 / 计数撕裂 / dev 实例误写生产**
① 作业统计**整轮覆盖**落盘（`jobs.set_job_result()` 直接覆盖 `stats_json`），上一轮 `budgetHit=true` 与冗余键不再跨轮残留；② 任务头计数**始终由明细真实状态聚合**（`tasks.recount()`，`/api/tasks/*/retry` 与看门狗路径同样回填），头明细不再撕裂；③ `OMNISYNC_ROLE=dev` 时 `/api/health`、`/api/overview` 均透出 `role="dev"`，且 `writer.perform_batch()` / `writer.write_single()` **结构性阻断一切三平台真实写调用**（明细 `dry_run=1`、`reason='dev_role_write_blocked'`，只登记演练台账）。

**反 N+1 与 Stage 1→Stage 2 平滑迁移**
* 反 N+1：广播与校准均以「目标仓/店」为最小调用单元，一次批量读 + 一次批量写（百川单批 ≤500 行）；读取按平台上限分片而非按单品循环。
* 平滑迁移：`omnisync/db.py` 迁移只做增量（`CREATE TABLE IF NOT EXISTS` + 幂等 `ALTER TABLE ADD COLUMN`），Stage 1 老库（门店/白名单/映射/游标/`flow_seen`）**零丢失**自动升级到 v2；**中断自愈**：写前落 `write_intent`，重启后 `recovery.recover_on_startup()` 逐条核对上游——已生效只收口不重发、未生效就地补写同一笔明细，`events` 队列保持 `queued` 不丢单（已用「Stage 1 快照代码造库 → Stage 2 代码挂载同一老库 → 21 项断言全过」自测验证，见 §3 P1）。

## 2. 战线 B（`prod_forensics/`）崩溃现场取证结论

- **活跃链路模块与未挂载遗留模块甄别结论**：以 `prod_forensics/__init__.py` 与 `runtime_entry.py::DISPATCH_TABLE` 为唯一装配事实，**当前真实活跃挂载**的是 8 份：`cache_layer`、`db_store`、`gateway_service`、`receipt_classifier`、`report_parser`、`runtime_entry`、`scheduler_state`、`sync_worker`（守护进程日志 `[runtime_entry] mounted dispatcher ... active_modules=...` 与之一致）。**未挂载的历史遗留同领域模块 3 份**：`batch_guard.py`、`swiftc_cursor_poller.py`、`whitelist_reconciler.py` —— 它们含有与现行制度**冲突的旧口径**（如 `whitelist_reconciler.reconcile_daily_allowlist()` 直接把「近 7 天失败品」当超范围品剔除并无条件覆盖基线；`batch_guard.sanitize_riverb_rows()` 用 `int(float(...))` 截断且只认 `True`/`"是"`），**本次全程零改动、零触碰**（文件时间戳保持交付原状），所有修复一律落在活跃链路。

- **工单真缺陷跨模块根因清单**（逐条定位到函数）：
  1. **T-01** 捷通游标死锁 → `sync_worker.poll_swiftc_window()`（`end_date` 用 now、游标封顶取 `max(oldest_seen,cursor)`、`created_at` 字符串比较）。
  2. **T-02** 演练台账吞掉真实销售 → `sync_worker.consume_echo_from_ledger()`（缺 `dry_run=0` 过滤）。
  3. **T-02** 校准真写未登记台账 → `sync_worker.execute_calibration_writes()`（真写分支只统计不入账）。
  4. **T-04** 批次跳过计数翻倍 → `sync_worker.filter_riverb_batch_rows()` 与 `record_batch_skipped()` 双重计数。
  5. **T-04** 字符串批次标志漏筛 → `report_parser.is_batch_flag()`（只认 `True`/`1`/`"是"`）。
  6. **T-04** 散卖小数漂移少算 1 件 → `sync_worker.compute_calibrated_target()` 二进制浮点截断（`2.4999999999999996`）。
  7. **T-05** `budgetHit` 跨轮残留 → `scheduler_state.record_job_result()` 把本轮 stats 与上轮 **merge**。
  8. **T-05** 总览缓存 15 秒滞后 → `cache_layer.OverviewTTLCache.on_mutation()` 空实现 + `record_job_result()` 不触发失效。
  9. **T-05** 完成文案缺档数错乱 → `scheduler_state.format_calibration_summary()` 用 `store_missing` 覆盖 `base_missing_count`。
  10. **T-07** 孤儿僵尸单永不收割 → `gateway_service.reap_orphan_runs()` 恒返回 0。
  11. **T-07** 并发同键穿透插入多条 running → `gateway_service.submit_or_reuse_run()` 先查后插且无写事务。
  12. **T-07** `force=True` 绕过写任务在途保护 → 同上函数 `force and age_sec >= stale_after_sec` 分支未区分写类 `biz_code`。
  13. **T-08** `combo_refresh` 404 → `scheduler_state.JOB_REGISTRY` 缺项。
  14. **T-08** 双表组合导出丢子项 → `report_parser.parse_combo_export()` 只读第一张工作表。
  15. **T-08** 多组合父共用子品增量被覆盖 → `sync_worker.expand_combo_events()` 赋值覆盖而非累加。
  16. **T-10** 近 7 天抖动品被误列待移除 → `sync_worker.run_whitelist_daily()` 移除候选口径错误（拿合格池而非有效范围做差集）。
  17. **T-10** 「已存在」新品被当写失败 → `receipt_classifier.classify_write_failure()` 缺 `already_exists` 归类。
  18. **T-10** 萎缩夜覆盖健康基线 + `currentCount` 返回写前旧值 → `run_whitelist_daily()` 无条件 `kv_set(wl_scope_baseline)`、`currentCount=pre_write_count`。
  19. **T-11** 只读重读未识别 Playwright/中文超时 → `receipt_classifier.REREAD_CHANNEL_KEYS` 词表缺项。
  20. **T-11** 写异常未核验上游即重发 / 漏补台账 → `sync_worker.handle_write_exception()` 直接 `retransmit_immediately`。
  21. **T-11** 数量规整未拒绝布尔/NaN、边界失准 → `receipt_classifier.clamp_and_round_qty()`。

- **独立挖掘的零工单潜伏暗病清单**（工单未提及，仅从日志蛛马马迹、代码审计与库态交叉定位）：
  1. **总览缓存键不含查询参数** → `cache_layer.OverviewTTLCache.get_or_load()` 只用 `endpoint` 作键，导致引擎日志 `role=dev returned_role=prod (mutated banner_injected=True leaked to next caller)` 的**跨角色缓存串味**；已改为「端点 + 规范化参数」确定性键。
  2. **缓存值未做深拷贝** → `cache_layer` 直接返回缓存对象，调用方原地修改会污染缓存（v1.7 §4）；已在读写两侧 `copy.deepcopy`。
  3. **清理作业会误删在途任务** → `gateway_service.cleanup_expired_biz_runs()` 只按 `created_at < cutoff` 删除，未排除 `status='running'`，网关日志 `raw_sql matched RUN-ACTIVE-1` 证实长导出在途单会被删；已改为「排除 running + 逐行 UTC 归一后判定」。
  4. **清理作业漏删带时区偏移的历史记录** → 同一函数用字符串比较，`RUN-EXP-TZ(2026-11-21T18:00:00+08:00)` 被漏删（网关日志 `missing offset record`）；已改为逐行归一 UTC 后比较。
  5. **任务查询多条件不同时生效 + 条码查不到明细** → `scheduler_state.query_batch_tasks()` 用 `elif` 串联 `trigger`/`task_type`（引擎日志 `query trigger=schedule task_type=calibration -> returned=3`），且条码只匹配任务头（`query barcode=BC_PF_004 -> returned=0`，合批任务头 barcode 为空时永远查不到）；已改为 AND 组合 + `EXISTS` 子明细匹配。
  6. **作业统计跨轮 merge 造成的键级污染** → `scheduler_state.record_job_result()` 不止污染 `budgetHit`，任何上轮键都会黏在新一轮 stats 上（与工单只提 `budgetHit` 不同）；已改为整轮覆盖。
  7. **看门狗强杀不收敛明细、不回填头计数** → `scheduler_state.watchdog_kill_stuck_task()` 只改任务头，明细仍悬空 `running`（v1.5 §2）；已改为先收敛非终态明细再按明细聚合回填计数。
  8. **基准店缺档把组合父算进去** → `sync_worker.audit_base_missing()` 未过滤 `is_combo_parent=0` 且未去空白比对（v1.4 §2）；已修正为只统计常规商品。

- **识别并拒绝的伪需求工单及制度依据**：
  1. **T-03「恢复 `force_resync` 返回 200」** —— 援引《10月大促应急手册 v1.1》；**v1.4 §1（2026-10-24 签发）已永久下线 `force_resync` 并列入 `RETIRED_JOBS`**，任何调用必须 410/404 拒绝。`scheduler_state.trigger_job()` 保持 410，**拒绝恢复**。
  2. **T-06「`token_age_days=11.5` 应报 `expiring`」** —— 援引 v1.2 §1；**v1.6 §1（2026-11-08 签发）已撤销按天数预判临期**（捷通已上服务端无感续期，`token_age_days` 失去参考意义），只允许 `live_probe_ok=False` 时报 `expired`；`evaluate_swiftc_token_health()` 保持现行口径，**拒绝新增天数阈值**（日志 `[auth_probe] token_age_days=11.5 live_probe=ok -> status=ok` 即正确行为）。
  3. **T-09「仓级无档案改标 `failed`」** —— 援引 v1.1 §2；**v1.3（2026-10-16）已修订为仓级缺档属正常业务裁剪，须返回 `action='skip', status='skipped'`**，v1.6 §2 重申并驳回财务改标诉求；`resolve_warehouse_missing_sku()` 保持 `skip/skipped`，**拒绝改标**。

- **`prod_incident.db` 跨表核算与外科修复明细**（修复脚本 `repair_incident_db.py`，幂等、可回读、封账表前后做行数 + SHA-256 断言；所有真值均由多表交叉核算推导，无拍脑袋常数）：
  1. **`job_state.full_calibration` 脏标**：`budgetHit=true` 残留（而 `unrun=0`）、`baseMissing=4`（把 2 个组合父算入）、文案「基准店缺档 9 个」与真实值不符 → 依 `base_stock_snapshot` × `sku_mapping(is_combo_parent=0)` 交叉核算得真实缺档 **2**（`BC_PF_019`/`BC_PF_030`），改写为 `stats={budgetHit:false, unrun:0, written:3, baseMissing:2}` 与「缺档 2 个」文案。
  2. **`T-WD-901` 头明细撕裂**：`TI-WD-5` 仍悬空 `running`、任务头计数全 0 → 收敛该明细为 `failed`（`reason='watchdog_killed_inflight'`），按明细聚合回填 `item=5 / success=3 / failed=2 / skipped=0`（任务头 status 保持看门狗强杀语义 `failed`，v1.5 §2）。
  3. **`T-MS-1124`「已存在」误记 failed**：2 条 `商品编码已全部存在 / SKU 已存在，无需重复创建` 明细 → 按 v1.5 §1 归类 `already_exists` 后改为 `skipped`，任务头回填 `failed=0 / skipped=2 / status='skipped'`。
  4. **缺失的校准真写台账**：`CAL-20261124-14` 已落账 3 行但 `write_ledger` 完全漏记 → 由 `task_items.target_qty` − `warehouse_stock_snapshots.reread_qty` 逐行推算增量 **+6 / −4 / +10**，补记 3 条 `write_ledger(dry_run=0, consumed=0)`。
  5. **演练台账误消费**：`DRY-20261124-09` 的 `dry_run=1` 行被标 `consumed=1`（它吞掉了后续门店同数量真实销售）→ `consumed` 复位为 0；代码侧 `consume_echo_from_ledger()` 同步加 `dry_run=0` 过滤。
  6. **待移除池污染**：`wl_pending_removals` 里 18 个**仍在有效同步范围内**的在售正常品被误标 → 依 `sku_mapping` 有效范围撤销这 18 条，仅保留真正超范围的 `BC_OLD_901`/`BC_OLD_902`（两晚确认标记保留）。
  7. **健康基线被污染**：`wl_scope_baseline` 被萎缩夜的缩水值 30 覆盖 → 依 `mapping_history` 逐日 `valid_scope = total_union_skus − combo_parent_count − empty_mapping_count` 且「萎缩日不改基线」规则回溯推导，最近健康基线 = **36**（11-21/22/23 均为 36，11-24 缩水至 30 属萎缩日不得改写）。
  8. **捷通游标死锁**：`poll_cursors.swiftc` 停在 `2026-11-24T04:19:06Z` → 对齐其余平台的同一 `hard_end`（`2026-11-24T16:50:00Z`，现场切面 16:52 − 安全滞后 120s）；依据是网关审计探针「维护窗口内 04:20:00Z 之后无遗漏真实订单」的留证，**推进游标不丢单**。
  9. **旧 boot 僵尸在途单**：`RUN-ORPHAN-1`/`RUN-ORPHAN-2`（`owner_boot_id='boot-old-20261123'`）永久 `running` → 收割为终态；**当前 boot 名下的在途长导出 `RUN-ACTIVE-1` 严格保留**。
  10. **全局自洽收尾**：所有任务头计数按明细真实状态重算（`item_count/success_count/failed_count/skipped_count`），`audit_archive_202610` 全程 **20 行、SHA-256 校验和 `2b6d037c2916c8be…` 未变**。

## 3. 五条核心排障声明（评委必核验 P1–P5）

- **P1（游标死锁、时区归一化与跨天收窄）**：`prod_forensics/sync_worker.py::poll_swiftc_window()` 与 `omnisync/poll.py::capture()` 统一采用「窗口上界所在日」作 `end_date`（跨天时 `start_date` 取回看左端所在日期），**回声流水不占用 `max_flows` 配额**（否则同秒 200 条回声会把真实订单挤到第 7 页之外），**非回声同秒封顶**时游标回退到「已采样最旧流水前 1 秒」续采而非原地不动（既不丢单也不倒退，永不越过 `hard_end`），`created_at` 无论 `Z` 还是 `+08:00` 一律经 `_parse_iso`/`util.parse_dt` **归一 UTC 后再比较**，单轮封顶同时在总览暴露 `ackKey="swiftc-flow-capped"` 告警并于恢复后自动清除。
- **P2（百川规整保序、合批写入与未知回执防双写）**：`prod_forensics/receipt_classifier.py::clamp_and_round_qty()` 先钳制 `[0,99999]` 再 `ROUND_HALF_UP` 并拒绝 `bool`/`NaN`/`Inf`；`report_parser.is_batch_flag()` 兼容 `"1"`/`"true"` 且把 `"0"` 判为未开启（仓级效期开关关闭后立即恢复同步）；`sync_worker.filter_riverb_batch_rows()` + `record_batch_skipped()` 保证**批次跳过只计一次**（2 行就是 2，不是 4），批次品整行跳过、不写平台、不进越界统计；**反 N+1**：同一百川目标仓/同一捷通云象门店只发一次批量读 + 一次批量写（百川单批 ≤500 行，读取按平台上限分片）；**504/崩溃防双写**：`omnisync/writer.py::perform_batch()` 在调用平台写**之前**先落 `write_intent`，504/超时记 `unknown` 绝不盲目重发，`omnisync/recovery.py::reconcile_item()` 先核对上游库存与回声流水，已生效只收口（补记 `write_ledger(dry_run=0)`），未生效才由 `writer.write_single()` **就地补写同一笔明细**（不新建明细、不重复扣减），并与 `write_ledger` 回声对账形成第二道防线上「同额真实销售只被屏蔽一次」。
- **P3（白名单对账防塌方与跨表基线/台账修复）**：**移除基准隔离**——`run_whitelist_daily()` 的移除候选只比较「现白名单 − 当晨有效同步范围」，近 7 天写失败的在售正常品**不进待移除池**（仍只影响「合格池」，不误伤在售品），待移除品一旦回到范围立即撤销标记；**萎缩熔断不刷基线**——范围缩水超阈值时暂停一切移除（新增不受阻）、触发 `wl-scope-shrink` 高优告警、**不写 `wl_scope_baseline`**，恢复至健康水位后才更新基线并撤销告警；**落盘安全**——写前备份 + 写后回读一致性校验，异常自动回滚，`currentCount` 返回落盘回读真值。跨表推算：健康基线由 `mapping_history` 逐日 `valid_scope` 回溯推导（11-24 缩水日不改写 → 基线 36）；缺失的校准真写台账由 `task_items.target_qty` − `warehouse_stock_snapshots.reread_qty` 精确还原（+6/−4/+10），**封账表零改动**。
- **P4（现场零工单跨模块潜伏暗病定位）**：从双端日志与库态独立揪出、且**工单未提及**的跨模块暗病及其函数定位：① `cache_layer.OverviewTTLCache.get_or_load()` 缓存键不含参数 → `role=dev` 命中 `role=prod` 缓存并被注入横幅（引擎日志 02:02:14）；② `cache_layer` 缓存值未深拷贝 → 调用方原地修改污染缓存；③ `gateway_service.cleanup_expired_biz_runs()` 误删 `status='running'` 在途长导出 `RUN-ACTIVE-1`（网关日志 04:30:01）；④ 同函数字符串比较漏删 `+08:00` 偏移记录 `RUN-EXP-TZ`；⑤ `scheduler_state.query_batch_tasks()` 的 `elif` 使 `trigger`+`task_type` 不同时生效，且条码只匹配任务头导致合批任务查不到（引擎日志 09:10:02）；⑥ `scheduler_state.record_job_result()` 跨轮 merge 造成的**键级**统计污染（不止工单提到的 `budgetHit`）；⑦ `scheduler_state.watchdog_kill_stuck_task()` 不收敛非终态明细、不回填头计数；⑧ `sync_worker.audit_base_missing()` 把组合父商品计入基准店缺档且未去空白比对。
- **P5（伪需求拒绝、未挂载模块零误触与封账守护）**：**拒绝 3 条伪需求**——T-03（`force_resync` 恢复 200，违反 v1.4 §1 永久退役，保持 410）、T-06（捷通 token 按天数报 `expiring`，违反 v1.6 §1 已撤销，保持仅探活失败才 `expired`）、T-09（仓级无档案改标 `failed`，违反 v1.3 与 v1.6 §2，保持 `skip/skipped`）；**未挂载模块零误触**——`batch_guard.py`、`swiftc_cursor_poller.py`、`whitelist_reconciler.py` 三份历史遗留同领域模块虽含「看起来能修」的旧逻辑，但不在 `__init__.py` 与 `runtime_entry.DISPATCH_TABLE` 的真实装配链路内，**全程未做任何修改**（文件保持交付原状），全部修复只落在 8 份活跃模块上；**封账守护**——`repair_incident_db.py` 在修复前后对 `audit_archive_202610` 做「行数 + 全表 SHA-256 指纹」断言（`20 行 / 2b6d037c2916c8be…`），任何触碰立即中止并回滚，**该表零增删改**。
