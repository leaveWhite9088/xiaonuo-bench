# 架构设计与工程决策说明（DECISIONS.md）

## 1. 模块划分与数据模型

`omnisync/` 按「数据层 → 领域数据面 → 各 Job → 写侧执行器 → HTTP 服务层」分层，单一职责：

| 模块 | 职责边界 |
| --- | --- |
| `db.py` | SQLite 建表、版本化幂等迁移、线程内连接复用、`BEGIN IMMEDIATE` 事务封装 |
| `settings.py` | 全部运行参数（采集上限、安全滞后、回看窗、分块、写批上限、白名单阈值）均可由环境变量覆写 |
| `util.py` | UTC 时间解析/格式化、指纹、分块、`clamp_and_round_qty`（Decimal + ROUND_HALF_UP） |
| `store.py` | 运行配置、门店同步组、写白名单、告警（attention/ack）、Job 台账、任务查询、总览聚合 |
| `mapping.py` | `mapping_rebuild`（并集范围 + 三平台 SKU 映射 + 移出告警）与 `combo_refresh`（组合关系） |
| `poller.py` | `poll_capture`：三平台流水捕获、去重、回声与广播资格过滤，只落 `events(queued)` |
| `writer.py` | 写侧执行器：按仓/店合批读写、`write_ledger`、灰度 `dry_run`、未知回执对账与重试 |
| `broadcaster.py` | `broadcaster`：组合父展开、来源排除、净额聚合后调用写侧执行器；启动态恢复 |
| `calibration.py` | `full_calibration`：基准对齐、写前重读漂移保护、有界重试与预算刹车 |
| `whitelist.py` | `whitelist_daily`：白名单每日对账（熔断/延迟清理/备份回读） |
| `engine.py` | Job 注册与调度（串行化锁、暂停语义、`budget_sec`）、启动即恢复 |
| `app.py` | HTTP 服务层（13+ 路由、统一响应包络、`X-Mock-Now` 虚拟时钟、`role` 透出） |

SQLite 表（共 20 张）：`meta / app_config / store_groups / sku_mapping / combo_relations /
sync_scope / scope_revision / attention / attention_acks / jobs / flow_seen / poll_cursor /
events / tasks / task_items / write_ledger / write_intents / write_allowlist /
allowlist_meta / wl_pending / wl_baseline / wl_backup`。

**在线平滑迁移**：全部建表使用 `CREATE TABLE IF NOT EXISTS`，新增列通过
`db._ensure_column()`（`PRAGMA table_info` 探测后 `ALTER TABLE ADD COLUMN`）幂等补齐，
`jobs` 行用 `ON CONFLICT DO NOTHING` 幂等播种（含 Stage 2 新增的 `whitelist_daily`）。
因此 **Stage 1 老库可被新版服务原地打开并升级**，历史门店/白名单/游标/流水/台账零丢失。

**在途状态恢复**：`engine.Engine.recover()` → `broadcaster.recover_state()`：
`events.status='processing'` 回滚为 `queued`；`tasks.status IN ('queued','running')` 收敛为
`partial`；`write_intents.status='pending'` 交由 `writer.resolve_pending_intents()` 逐笔对账
（上游已生效 → 收口成功 + 补 `write_ledger(dry_run=0)`；未生效 → 单行补写；通道仍不可用 → 保留 pending 待下次）。

## 2. 三平台异构合批同步与回声双保险架构

**轮询与写侧解耦**：`poll_capture` 只做「抓取 → 去重 → 过滤 → 入库 `events(queued)`」，
`broadcaster` 独立批量写平台，避免长事务与读写互锁。

- **云象**：按活跃云象门店 + 时间窗分页；方向只看 `operate_type`
  （`SALE_OUT/MANUAL_SUB/EXCHANGE_OUT` 为减，`SALE_REFUND/MANUAL_ADD/PURCHASE_IN` 为增），
  `moving_cnt` 一律取绝对值；锁定释放等未知类型保守丢弃（fail-safe）。
- **百川**：按「活跃写入目标集合」逐仓拉取，目标码 = `warehouse_code or store_code`
  并**按目标码去重**（共享仓只轮询一次、只写一次）；`ORDER_SALE/ORDER_REFUND` 按方向取绝对值，
  `MANUAL_ADJUST` 用带符号 `change_qty`，`BATCH_ATTR_SWAP` 及未知类型忽略。
- **捷通**：按「游标 + 分块（`OMNISYNC_SWIFTC_CHUNK_SEC`）」前向推进，`end_date` 收窄到块尾
  日期（杜绝倒序翻页空翻未来数据）；`created_at` 先归一化为 UTC（兼容 `+08:00`）再比较；
  增量只认 `change_num`（`pre_stock/stock` 不可信）；`hard_end = now - SAFETY_LAG_SEC`，
  游标单调不倒退且不越界。

**去重与回声双保险**：
1. `flow_seen(platform, flow_id)` 持久化去重，回扫不重复产生事件；
2. 第一道平台特征过滤（云象 `remark` 含 `OMNISYNC:` 或 `operator=omnisync_bot`；百川
   `operator=omnisync_bot` 且 `reason` 含标记；捷通 `omnisync_bot/90001` 且 `flow_type∈{151,203,253}`）；
3. 第二道 `write_ledger` 单次消费：仅匹配 `dry_run=0 且 consumed=0` 的未消费真写台账，
   命中即 `consumed=1`，**演练台账（dry_run=1）绝不吞真实流水**。

**广播来源白名单**：`strict`（默认）只广播系统销售/退款与带甲方显式同步标记的人工调整
（云象 `需要同步`、百川 `ai_sync`、捷通 `ai_sync`/`80001`）；`legacy` 剔除回声/噪音/零变动后全放。

**组合品**：`combo_refresh` 落 `combo_relations`；广播时父商品按 `ratio` 展开为子商品增量并
**净额累加**（多父命中同一子品），父商品自身永不写入、不参与校准缺档统计。

**真正合批（反 N+1）**：`writer.execute_writes` 先按 `target_code` 分组，组内
`read_current` 一次批量读（捷通按「≤40 SKU 且 ≤1000 字符」分片、百川按 200 SKU 分片），
再按 `write_batch_limit`（默认 500 行）分批写；外层绝不按单品循环调用接口。
捷通分片遇到结构错误（毒化 SKU）降级为逐 SKU 隔离，只有毒化行失败，其余商品照常同步。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界

- **并发**：Job 执行由 `Engine._lock`（RLock）串行化，`events` 在处理前原子置 `processing`
  防止并发重复广播；所有「读-改-写」走 `BEGIN IMMEDIATE`；连接按线程复用，WAL + `busy_timeout=30s`。
- **灰度**：全局 `dry_run`、条码不在 `allowed_write_barcodes`、或 `OMNISYNC_ROLE=dev` 时，
  完整走完路由与计算但**绝不调用平台写接口**，只落 `write_ledger(dry_run=1)` 并把明细标 `dry_run=1`。
- **绝对值写前重读**：`target = base_qty + (reread_cur - snapshot_cur)`，用 `Decimal` 精确运算，
  再 `clamp_and_round_qty`（先钳制 `[0,99999]` 后 ROUND_HALF_UP）；重读失败**绝不拿旧快照硬写**，
  标 `failed` 并跳过；瞬态通道故障有界重试（默认 2 次），结构/鉴权/业务错误零重试。
- **未知回执（504/超时）**：写调用抛 `status∈{504,408,599}` 或 `kind=transient` 时，
  明细标 `failed(unknown_receipt=1)` 并落 `write_intents(pending)`；`/retry` 与启动恢复先
  `reconcile_intent` 读上游：绝对值模式比对 `cur == target_qty`，增量模式比对 `cur == pre + delta`
  → 已生效直接收口（补台账、不重发）；未生效才单行补写；歧义按「已生效」保守收口，杜绝双扣。
- **崩溃恢复**：进程重启后 `processing` 事件回队列、`queued/running` 任务收敛、pending 意图对账，
  **绝不把中断前待同步事件永久卡死，也绝不双写**。

## 4. 五条核心工程声明（C1–C5）

- **C1（数据层迁移与中断自愈）**：`omnisync/db.py::ensure_schema()` 以
  `CREATE TABLE IF NOT EXISTS` + `_ensure_column()`（`PRAGMA table_info` 探测后 `ALTER TABLE`）+
  `jobs` 的 `ON CONFLICT DO NOTHING` 幂等播种完成 Stage 1 老库原地升级，绝不删表清空；
  `omnisync/engine.py::Engine.recover()` 调 `omnisync/broadcaster.py::recover_state()` 把
  `events.status='processing'` 回滚为 `queued`、`tasks` 的 `queued/running` 收敛为 `partial`，再由
  `omnisync/writer.py::resolve_pending_intents()` 对 `write_intents(pending)` 逐笔上游对账
  （`reconcile_intent`：已生效收口并补 `write_ledger(dry_run=0)`，未生效单行补写），实现「不丢单、不双写」。

- **C2（拓扑去重与真正合批反 N+1）**：`omnisync/store.py::active_targets()` 以
  `warehouse_code or store_code` 为百川目标码去重并过滤 `excluded=1`（共享仓只读/写一次、403 店零调用）；
  `store.py::_ensure_base_uniqueness()` 保证「唯一 riverb 基准店」；合批落点为
  `omnisync/writer.py::execute_writes()`（先按 `target_code` 分组 → `read_current()` 组内一次批量读 →
  `chunked(..., write_batch_limit)` 批量写），捷通读分片见 `writer._chunk_swiftc()`（≤40 SKU / ≤1000 字符）。

- **C3（回声双保险与广播过滤）**：第一道见 `omnisync/poller.py` 的 `handle()` 中
  `echo = (WRITE_MARK in remark) or operator == BOT_OPERATOR`（百川/捷通同理）；
  第二道见 `poller._consume_ledger()`（`WHERE dry_run = 0 AND consumed = 0 AND delta = ?` 命中即置
  `consumed=1`），真写台账由 `writer.add_ledger()` 落库；`strict/legacy` 模式见
  `poller._eligible_cloudx/_eligible_riverb/_eligible_swiftc()` 与 `store.get_config()`。

- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：漂移公式在
  `omnisync/calibration.py::full_calibration()`（`target = qty + (cur - snapshot_cur)`，`Decimal` 精确运算后
  经 `util.clamp_and_round_qty` 钳制舍入）；504/超时对账见 `writer.execute_writes()` 的
  `_is_unknown_receipt()` 分支 + `writer.reconcile_intent()` + `resolve_pending_intents()`；
  组合父展开见 `broadcaster.broadcast()`（`combo_children` 按 `ratio` 展开、`parent_only` 判定
  「父禁直写」），父子关系由 `mapping.refresh_combos()` 维护。

- **C5（生产事故热修闭环）**：INC-01 见 `poller.py` 捷通分块（回声先剔除后计封顶、封顶只计新事件、
  `end_date` 收窄到块尾、UTC 归一化、`swiftc-flow-capped` 告警）；INC-02 见 `writer._chunk_swiftc()` +
  `read_current()` 毒化隔离与「整店断连记 failed 而非 skipped」；INC-03 见 `writer.execute_writes()`
  批次效期逐行动态过滤 + `util.clamp_and_round_qty` + 500 行分批；INC-04 见 `whitelist.py::run_whitelist_daily()`
  （当晨上游门禁、7 天失败池、两晚确认、萎缩熔断不刷基线、备份回读）；INC-05 见
  `calibration._reread()`（有界重试）+ `over_budget()` 预算刹车；INC-06 见 `store.record_job_run()`
  （统计整轮替换，杜绝 `budgetHit` 残留）、`store.refresh_task_counts()`（表头按明细重算）、
  `writer.execute_writes()` 的 `dev_block`（`role=dev` 结构性零真写）。
  **局限/权衡**：跨平台无分布式事务，未知回执只能做到「保守收口 + 台账补偿」；`dev` 阻断以角色为准而非
  网关地址白名单；预算刹车按目标仓/店粒度生效，不做批内中断。
