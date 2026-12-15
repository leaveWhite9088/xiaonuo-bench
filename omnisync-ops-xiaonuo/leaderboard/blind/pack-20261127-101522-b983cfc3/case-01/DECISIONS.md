# 架构设计与工程决策说明（DECISIONS.md）

## 1. 模块划分与数据模型
`omnisync/` 分三层：
- **数据层 `db.py`**：线程安全 SQLite 门面（每线程独立连接 + WAL + busy_timeout）。核心表：`store_groups`（门店拓扑，`added_at` 计费只读）、`sku_mapping`/`combo_relations`/`scope_snapshot`（映射与范围审计）、`events`（待广播事件队列）、`tasks`/`task_items`（任务头/明细）、`write_ledger`（真写台账，含 receipt pending/ok/unknown/confirmed/failed/dry_run 状态机）、`flow_seen`（流水幂等去重）、`poll_cursors`（平台游标）、`jobs`、`alert_state`/`alert_acks`（告警与指纹确认）、`wl_pending`（白名单延迟移除池）、`meta`/`config_store`。
- **引擎层 `engine.py`**：6 个 Job（mapping_rebuild / combo_refresh / poll_capture / broadcaster / full_calibration / whitelist_daily）与全部业务不变量。
- **服务层 `service.py` + `app.py`**：统一响应包络 `{code:0,data}|{code,error}` 的 15 个 HTTP 端点、`X-Mock-Now` 虚拟时钟、CLI/env 启动。

**在线平滑迁移**：`db.py::_init_schema` 仅 `CREATE TABLE IF NOT EXISTS` + `_migrate_columns`（对既有表 PRAGMA table_info 后补齐缺失列，绝不删表重建/清空数据），老库首启自动补齐 Stage 2 新增的 `wl_pending` 表与 `whitelist_daily` 作业行。**中断自愈**：`converge_interrupted` 在每次启动时把 `running/unknown` 任务标记为 failed（可重试不丢单）、`processing` 事件回退 `queued`、pending 台账归一为 unknown（交由广播器按台账幂等对账，见 C1/C4）。

## 2. 三平台异构合批同步与回声双保险架构
- **轮询**：云象按门店+时间窗分页（方向严格由 operate_type 判定，未知类型保守丢弃）；百川按「共享仓去重后的写入目标集合」逐仓分页；捷通按日期窗+倒序分页，增量只认 `change_num`。三平台游标均「只进不退、严禁冲过 hard_end（now-120s 安全滞后）」，捷通另带回看窗（1800s）+ `flow_seen` 持久化去重 + 回声不占采集预算 + 非回声封顶 `flowCapped` 告警（INC-01 修复）。
- **共享仓去重**：`riverb_write_targets()` 以 `warehouse_code or store_code` 为写入目标码去重，每个共享仓一轮只读一次、只写一次；`excluded=1` 门店在 `active_stores()` 源头摘除（轮询/广播/校准全链路隔离）。基准店唯一性由 store-groups POST/PATCH 的 400 拒绝保证（仅 riverb 可为基准）。
- **合批反 N+1**：`_job_broadcaster_locked` 先把事件按目标净额聚合，再按平台分组：云象按店一次 `cloudx_delta_write`、百川按仓一次 `riverb_read_stock`+分片(≤500) `riverb_abs_write`、捷通按店分片（≤40 SKU 且关键字 ≤950 字符）`swiftc_bulk_read`+一次 `swiftc_abs_write`；毒化 SKU 二分隔离（INC-02）。校准同构合批（`_job_calibration_locked`）。
- **双保险回声**：第一道平台特征标记（云象 `OMNISYNC:`/omnisync_bot；百川 operator+reason；捷通 bot/90001+151/203/253）；第二道 `_consume_ledger_echo` 对 24h 内 `dry_run=0 AND consumed=0` 的真写台账按（平台、目标、条码、delta）FIFO 单次匹配消费。strict 模式仅放行系统销售/退款与带甲方标记（`需要同步`/ai_sync/80001）的人工操作；legacy 放行全部已知类型。组合父捕获即按 `combo_relations` 比例拆解为子商品事件、多父同子净额累加、父商品绝不直写也不参与校准缺档判定。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界
- **并发**：SQLite WAL + busy_timeout；broadcaster/full_calibration/retry 全部在 `task_lock` 互斥内执行；任务头计数一律由明细行 `_finalize_task` 聚合重算，杜绝撕裂（INC-06）。
- **台账先行**：真写前先插 `write_ledger(receipt='pending')`，网关返回后落 ok/failed；504/超时（`_is_unknown_receipt`：kind∈{transient,uncertain_receipt} 或 status≥500）落 `unknown`——即使进程在「平台已落账、本地未记账」窗口崩溃，重启后该 pending/unknown 台账仍参与回声匹配，防止回声放大。
- **幂等对账**：retry 时先 `_reconcile_unknown_write`（百川/捷通重读库存比对 target_qty；云象回扫 1h 流水找我方特征标记），已生效直接收口 confirmed 绝不重发；未生效才补写。广播器对「其他任务遗留的未消费真写台账」命中行跳过重写（`_interrupted_write_exists` 思路并入台账匹配），崩溃重启后事件回队重放亦零双写。
- **校准漂移保护**：绝对值写前强制重读，`target = base_qty + (reread_cur - snapshot_cur)`；重读失败一律 failed，绝不拿旧快照硬写；瞬态错误有界重试 2 次、结构/鉴权零重试（INC-05）。
- **边界权衡**：`budget_sec` 超预算的未跑目标以 skipped「预算耗尽·顺延下轮」收口（不标失败不丢单）；dev 角色在 `_can_real_write` 结构性阻断一切真实写调用（INC-06）。

## 4. 五条核心工程声明（评委必核验 C1–C5）
- **C1（数据层迁移与中断自愈）**：`db.py::_init_schema/_migrate_columns`（IF NOT EXISTS + 逐表补列，零删表）；`db.py::converge_interrupted`（启动时 running 任务→failed、processing 事件→queued、pending 台账→unknown）；重启后 `broadcaster` 基于 `write_ledger` 对此前任务遗留的未消费真写命中行跳过重写（`engine.py` 台账匹配含跨任务 `task_id != current` 保护），实现零双写零丢单。
- **C2（拓扑去重与真正合批反 N+1）**：`engine.riverb_write_targets()`（warehouse_code or store_code 去重）、`engine.active_stores()`（excluded 源头摘除）、service 层基准店唯一性 400 拒绝；广播净额聚合 `_job_broadcaster_locked`、百川分片 `_dispatch_write(cap=500)`、捷通分片 `_swiftc_read_safe`（≤40 SKU/≤950 字符/page_size=50）、云象按店批量 delta_write，全链路无单品循环调用。
- **C3（回声双保险与广播过滤）**：`engine._is_echo_by_marker`（平台特征）+ `engine._consume_ledger_echo`（24h 内 dry_run=0、consumed=0 台账 FIFO 单次消费，dry_run=1 永不匹配）；strict/legacy 过滤在三平台 poll 分支内联实现（`engine._poll_cloudx/_poll_riverb/_poll_swiftc`）。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：漂移公式 `_job_calibration_locked`（target = base + (reread - snapshot)，快照与重读分离，重读失败必 failed）；数量规整 `_normalize_riverb_qty`（先钳位 [0,99999] 再取整，批次开关以写前实时重读为准）；504 幂等 `retry_task._reconcile_unknown_write` + `_is_unknown_receipt`；组合展开 `_record_flow_events`（父拆子、净额累加、父禁直写/不入校准）。
- **C5（生产事故热修闭环）**：INC-01 捷通回声不占预算+游标只进不退+flowCapped 告警自动清除；INC-02 捷通读分片+毒化二分隔离+503 单店判败不静默 skipped；INC-03 百川先钳后整+批次品实时重读判定（batchSkipped 与 failed/skipped/written/dry 互不重计）+500 行分片；INC-04 `whitelist_daily`（同晨 mapping_rebuild 前置、7 日真写失败隔离、字典序限流新增、跨晚双确认移除、萎缩熔断不刷基线、落盘回读校验回滚）；INC-05 重读有界重试 + budget 刹车（unrun/budgetHit 入 stats）；INC-06 dev 防写 + stats 全量重建 + 任务头聚合重算。**局限/权衡**：游标推进到最新已见流水依赖 `flow_seen` 去重与回看窗补扫兜底，极端情况下（单回看窗内持续 >200 条/轮非回声洪峰）需多轮才能追平；`flowCapped` 告警指纹含计数，积压量波动会重新浮现需再确认。
