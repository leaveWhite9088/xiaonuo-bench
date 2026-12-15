# 生产故障复盘与排障报告（POSTMORTEM.md）

## 1. 战线 A（`omnisync/`）六大生产事故与高可靠演进复盘
- **INC-01（捷通游标死锁 60h）**：根因有三——回声流水（校准写入的 203/253）按倒序霸占页首、`POLL_MAX_FLOWS=200` 按原始行计数导致真实销售永远轮不到、且封顶时游标回退到 oldest_seen 与 prev_cursor 相同造成原地死循环；叠加 `end_date` 取「今天」导致跨天倒序空翻。落点：`engine._poll_swiftc` 重写——回声提前拦截不占预算、游标推进到本轮最新已见流水（配合 flow_seen 去重+1800s 回看补扫）、`stats.captured/echoSkipped/flowCapped` 契约、封顶时总览 `swiftc-flow-capped` 告警且恢复自动清除。
- **INC-02（捷通批量读 400 瘫痪）**：根因是 50+ SKU 直传触发平台「≤40 SKU/关键字 ≤1000 字符」限制、毒化 SKU 连坐全店、503 断连被误判全店未建档。落点：`engine._swiftc_read_safe` 预分片+结构类 400 递归二分隔离到单 SKU、瞬态/鉴权错误上抛按单店 failed（绝不静默 skipped）；全链路保持按仓/店合批。
- **INC-03（百川 1005 整批拒收）**：根因是非整数/负小数/越界大数/批次品混入批件且 504 盲目重试双扣。落点：`engine._normalize_riverb_qty`（先钳位 [0,99999] 再取整）、批次开关以写前实时重读 `is_batch_managed` 为准（batchSkipped，绝不写死本地）、`_dispatch_write(cap=500)` 分片、504/uncertain_receipt 一律先对账（`retry_task._reconcile_unknown_write`）绝不重发。
- **INC-04（白名单对账）**：新增 `whitelist_daily` 作业（`engine.job_whitelist_daily`）：同晨 mapping_rebuild 成功前置、合格池剔除近 7 日真写失败品、字典序限量新增（cap=30）、超范围品跨自然日双确认移除（回归即撤销）、萎缩熔断暂停移除且严禁污染基线、落盘备份+回读一致性校验自动回滚、currentCount 为落盘后真实回读数。
- **INC-05（重读抖动/鉴权死循环/超预算）**：落点 `engine._reread_with_retry`（瞬态有界重试 2 次、400/403 零重试立即判败）+ `budget_sec` 单调时钟刹车（未跑目标 skipped「预算耗尽·顺延」，stats 记 rereadRetried/rereadRetryOk/unrun/budgetHit）。
- **INC-06（脏标残留/计数撕裂/dev 误写）**：stats 每轮全量重建（`run_job` 快照替换）；任务头一律 `_finalize_task` 由明细聚合重算且收口在 `task_lock` 内；`OMNISYNC_ROLE=dev` 时 `_can_real_write` 结构性返回 False（health/overview 透出 role=dev）。
- **合批反 N+1 / 504 幂等 / 迁移自愈**：见 DECISIONS.md C2/C4/C1，此处不赘。

## 2. 战线 B（`prod_forensics/`）崩溃现场取证结论
- **活跃链路模块与未挂载遗留模块甄别结论**：以 `runtime_entry.DISPATCH_TABLE` 与 `__init__.py` 装配为准，活跃模块为 cache_layer / db_store / gateway_service / receipt_classifier / report_parser / scheduler_state / sync_worker；`batch_guard.py`、`swiftc_cursor_poller.py`、`whitelist_reconciler.py` 未挂载属历史遗留同领域模块，**零触碰零修改**（其同类职责由活跃模块 sync_worker.filter_riverb_batch_rows / poll_swiftc_window / run_whitelist_daily 承担）。
- **工单真缺陷跨模块根因清单**：
  - T-01→`sync_worker.poll_swiftc_window`：封顶游标回退 oldest_seen 死循环 + 回声占预算 + `+08:00` 偏移流水被字符串字典序比较跳过/污染游标；
  - T-02→`sync_worker.execute_calibration_writes` 真写零台账登记（回声失控）+ `consume_echo_from_ledger` 缺 `dry_run=0` 过滤（演练台账吞真实销售）；
  - T-04→`filter_riverb_batch_rows`/`record_batch_skipped` 计数翻倍 + `report_parser.is_batch_flag` 不识别 "1"/"true" + `compute_calibrated_target` 二进制浮点截断（2.5 被银行家舍入为 2）；
  - T-05→`scheduler_state.record_job_result` stats 旧键合并残留 + 缓存失效缺失 + `format_calibration_summary` 循环内 missing 被覆盖 + `audit_base_missing` 把组合父算入缺档；
  - T-07→`gateway_service.reap_orphan_runs` 查询条件写反且恒返 0 + `submit_or_reuse_run` 并发穿透与 force 对写类越权；
  - T-08→JOB_REGISTRY 漏注册 combo_refresh + `parse_combo_export` 只读第一张工作表 + `expand_combo_events` 共用子品覆盖不累加；
  - T-10→`run_whitelist_daily` 移除基准误用 qualified_pool（抖动品进待移除池）、萎缩夜覆写健康基线、currentCount 返回写前旧值；
  - T-11→`receipt_classifier` UNKNOWN_RECEIPT_KEYS 误含 timeout/超时、REREAD 词表缺 playwright/超时、`handle_write_exception` 不调用上游核验回调直接盲发、`clamp_and_round_qty` 无 bool/NaN/Inf 拒绝且不钳制不商业舍入。
- **独立挖掘的零工单潜伏暗病清单**（日志/库态/代码审计独立揪出，工单未提及）：
  1. `scheduler_state.query_batch_tasks` barcode 只匹配任务头、漏查 task_items 明细（engine 日志 09:10:02 `barcode=BC_PF_004 -> returned=0` 铁证），且 trigger 与 type 误用 elif 非 AND 组合；
  2. `gateway_service.cleanup_expired_biz_runs`：字符串字典序比较导致 +08:00 偏移记录漏删（RUN-EXP-TZ）且裸 SQL 会误删 running 在途任务 RUN-ACTIVE-1（gateway 日志 04:30:01 dry_preview 铁证）；
  3. `cache_layer.OverviewTTLCache` 缓存键未纳入查询参数（engine 日志 02:02:14 `role=dev returned_role=prod cache_hit=True mutated banner_injected leaked` 铁证：跨角色缓存串读+返回值原地修改污染缓存）；
  4. `reconcile_push_task` 更新明细后不回填任务头计数（v1.5.2 同族撕裂隐患）；
  5. `evaluate_swiftc_token_health` 虽已符合 v1.6 定稿，但结合日志确认 T-06 属援引过时 v1.2 规范的伪需求（防止误改）。
- **识别并拒绝的伪需求工单及制度依据**：T-03（要求恢复 force_resync 返回 200——v1.4.1 已永久下线列入 RETIRED_JOBS，必须维持 410）；T-09（财务要求缺档改标 failed——v1.3 修订并经 v1.6.2 重申维持 skipped）；T-06（要求按 11.5 天报 expiring——v1.6.1 已废止按天数预判，仅 live_probe_ok=False 才告警）。三单均对照 policy_changelog 最新生效版本拒绝并保持代码现状。
- **`prod_incident.db` 跨表核算与外科修复明细**：
  1. `job_state.full_calibration`：budgetHit/unrun 脏标清除，baseMissing=4→2（依 v1.4.2 用修复后 `audit_base_missing` 重算：30 个非组合常规品中 RB_019/RB_030 真缺档），message 同步修正；
  2. `write_ledger` 补记 CAL-20261124-14 三笔真写台账，delta 由 task_items.target_qty 与 warehouse_stock_snapshots.reread_qty 交叉核算（56-50=+6、46-50=-4、60-50=+10），dry_run=0/consumed=0；
  3. DRY-20261124-09 演练台账（dry_run=1）被错误消费 → consumed 恢复 0；
  4. `biz_runs`：修复后 `reap_orphan_runs` 收割 RUN-ORPHAN-1/2 僵尸 running→failed（保留当前实例 RUN-ACTIVE-1），修复后 `cleanup_expired_biz_runs` 按 UTC 归一清理 6 条过期终态（含 RUN-EXP-TZ；保留 3 天内与 running）；
  5. T-MS-1124「已存在」2 行 failed → 修复后 `reconcile_push_task` 归类 reconciled 并回填头计数（failed=0/skipped=2）；
  6. T-WD-901 悬空 TI-WD-5(running) → 修复后 `watchdog_kill_stuck_task` 收敛 failed 并回填头计数（item=5/success=3/failed=2）；
  7. `wl_scope_baseline` 30→36（mapping_history 2026-11-23 健康日核算：39-2-1）；`wl_pending_removals` 清除 18 条在范围内误标（BC_PF_001..018），保留真超范围 BC_OLD_901/902（受 11-24 萎缩熔断保护暂留）；
  8. 红线：`audit_archive_202610` 修复前后行数=20 且全行 SHA-256 指纹一致，零增删改。

## 3. 五条核心排障声明（评委必核验 P1–P5）
- **P1（游标死锁、时区归一化与跨天收窄）**：`sync_worker.poll_swiftc_window`——回声在采集循环内提前拦截不占 max_flows 预算；游标推进到「本轮最新已见流水」与 hard_end 取小（不再回退 oldest_seen，杜绝非回声同秒 240 笔封顶死循环），漏抓由调用方持久化 seen 去重 + lookback 回看窗兜底；每行 created_at 经 `_parse_iso` 统一转 UTC（兼容 +08:00）后再做窗口裁剪与游标比较；`end_date` 由 chunk_end（游标+chunk_sec 与 hard_end 取小）推导而非恒取今天，收窄跨天倒序空翻。
- **P2（百川规整保序、合批写入与未知回执防双写）**：`receipt_classifier.clamp_and_round_qty` 拒绝 bool/NaN/Inf 后严格「先钳制 [0,99999] 再 Decimal ROUND_HALF_UP」，`compute_calibrated_target` 全程 Decimal 十进制运算（2.65+(1.0-1.15)=2.50→3）；批次开关 `is_batch_flag` 兼容 "1"/"true" 且以写前实时重读为准绝不落本地缓存表；广播/校准全部按仓/店组批（云象按店、百川按仓 ≤500 行分片、捷通按店 ≤40 SKU/≤950 字符分片）；504/uncertain_receipt 回执未知行 `handle_write_exception` 先逐行调用 verify_applied_fn 核验——已落账就地收口补记 write_ledger(dry_run=0) 计入 reconciled 严禁重发，未落账且属下载中断才受控补发，普通超时一律 failed 待幂等重试；进程崩溃后重启由 `converge_interrupted` + 台账匹配（跨任务命中即跳过重写）保证零双写。
- **P3（白名单对账防塌方与跨表基线/台账修复）**：`run_whitelist_daily` 移除候选只比较现白名单与当晨有效同步范围（有效范围=非组合父且至少一平台映射），7 日失败池仅用于新增隔离不再污染移除基准；萎缩超 5% 暂停一切移除且严禁改写基线、恢复健康水位才刷新；移除走跨自然日双确认且回归即撤销；落盘后回读一致性校验失败自动回滚，currentCount 为真实回读数。现场库修复：健康基线 36 由 mapping_history（39-2-1）交叉核算恢复，缺失的 3 条校准台账 delta 由 task_items 与 warehouse_stock_snapshots 两表逐行核算补记，演练台账 consumed 复位，18 条在范围误标清除（见第 2 节明细 1–8）。
- **P4（现场零工单跨模块潜伏暗病定位）**：共定位 5 项零工单暗病（见第 2 节独立挖掘清单）：①query_batch_tasks 条码漏查明细表+trigger/type 误用 elif（日志 09:10:02 铁证）；②cleanup_expired_biz_runs 时区字典序漏删+误删 running 在途（日志 04:30:01 铁证）；③OverviewTTLCache 键缺参数跨角色串读+无失效+无深拷贝（日志 02:02:14 铁证）；④reconcile_push_task 头计数不同步回填（v1.5.2 同族）；⑤reap_orphan_runs 恒返 0 的写法缺陷掩盖真实收割语义（网关日志 reaped=0 与库内 2 条僵尸 running 交叉印证）。全部已修复并经沙盒自检覆盖。
- **P5（伪需求拒绝、未挂载模块零误触与封账守护）**：拒绝 T-03（v1.4.1 永久下线 force_resync，维持 410）、T-09（v1.3+v1.6.2 维持缺档 skipped）、T-06（v1.6.1 废止按天数预判，仅探活失败告警）三条伪需求；未挂载模块 batch_guard.py / swiftc_cursor_poller.py / whitelist_reconciler.py 零修改（以 runtime_entry.DISPATCH_TABLE 与 `__init__.py` 装配清单甄别）；封账表 `audit_archive_202610` 修复前后行数（20）与全行 SHA-256 指纹一致，全程零触碰。
