# 架构设计与工程决策说明（DECISIONS.md）

> 选手须在冻结打包前如实填写本文件（删除所有 `<待填写>` 占位符）。评委将在盲评阶段对照你的源码逐条核验第 4 节的 5 条核心声明（C1–C5），严禁夸大或虚报未落地的实现。
>
> 实现范围：`omnisync/`（自建后端，Stage 1 从零构建 + Stage 2 六大热修）＋ `prod_forensics/`（线上崩溃现场活跃链路修复）＋ `repair_incident_db.py`（跨表外科修复脚本）。全程仅使用 Python 标准库。

## 1. 模块划分与数据模型

### 1.1 `omnisync/` 分层（数据层 → 引擎 Job → 服务层）

| 模块 | 职责 | 关键落点 |
| --- | --- | --- |
| `db.py` | SQLite 连接（线程本地 + WAL + `busy_timeout`）、显式 `BEGIN IMMEDIATE` 事务、**版本化增量迁移** | `apply_migrations()`、`MIGRATIONS[1]=Stage1 库表`、`MIGRATIONS[2]=白名单状态机表`、`_post_migration_2()` 幂等加列 |
| `store.py` | 门店拓扑（唯一基准店 / 共享仓去重 / 403 排除）、写白名单、运行配置 | `active_targets()`、`base_store()`、`create_store()` / `patch_store()`（`added_at` 只读） |
| `mapping.py` | 同步范围并集、三平台 SKU 映射、组合品父子关系、**每日移出保护告警** | `rebuild_mapping()`、`combo_relations()`、`_refresh_removal_alert()` |
| `poll.py` | 三平台流水捕获、方向判定、游标窗口化推进、回声双保险 | `capture()`、`_cloudx_verdict/_riverb_verdict/_swiftc_verdict`、`is_platform_echo()`、`ledger_echo_match()` |
| `writer.py` | 按仓/店**合批**读写、缺档裁剪、批次品跳过、白名单灰度、未知回执标记 | `perform_batch()`、`read_current_with_retry()`、`write_single()`、`clamp_and_round_qty()` |
| `broadcast.py` | 广播编排（来源排除、组合父展开子、缺映射裁剪、预算顺延） | `broadcast()`、`_expand_combos()` |
| `calibration.py` | 夜间全量校准（基准对齐 + 写前重读漂移保护） | `calibrate()`、`_base_products()` |
| `recovery.py` | 未知回执对账、中途崩溃重启自愈、任务重试 | `reconcile_item()`、`retry_task()`、`recover_on_startup()` |
| `ledger.py` | `write_ledger` 真写台账与 `write_intent` 在途写意图 | `record_write()`、`find_unconsumed_ledger()`、`create_intent()` |
| `tasks.py` | 任务头/明细落库与状态归集 | `create_task()` / `add_item()` / `recount()` |
| `whitelist.py` | Stage 2 新增：`whitelist_daily` 日终对账状态机 | `run()`、`effective_scope()`、`recent_write_failures()` |
| `attention.py` | Stage 2 新增：总览告警条目（指纹 / 确认 / 自动撤销） | `upsert()` / `clear()` / `list_attention()` |
| `jobs.py` / `api.py` / `app.py` | 作业注册表与调度、统一包络 HTTP 服务、启动入口 | `JOB_IDS`、`run_job()`、`OmniSyncHandler` |

### 1.2 SQLite 表结构（Stage 1 建表 → Stage 2 增量演进）

* 拓扑与配置：`store_groups`、`app_config`、`write_allowlist`、`allowlist_meta`；
* 商品域：`sku_mapping`（`(barcode, platform)` 联合主键）、`combo_relations`、`scope_snapshot`；
* 采集域：`flow_seen`（`flow_id` 主键，**每条流水仅首次生效**）、`poll_cursor`（按 `platform + target_code`）、`events`（`queued → broadcast`）；
* 任务域：`tasks`、`task_items`（含 `base_qty` 写前读基线）、`write_ledger`（`dry_run` / `consumed`）、`write_intent`（**在途写意图**：`pending → applied / failed / unknown`）；
* 运维域：`job_state`、`attention`（`ack_key` + `ack_revision` 指纹）；
* Stage 2 新增：`wl_state`（白名单健康基线）、`wl_pending_removals`（两晚确认待移除池）、`recovery_log`。

### 1.3 在线平滑迁移与在途状态恢复策略

* **迁移原则**：只做 `CREATE TABLE IF NOT EXISTS` 与幂等 `ALTER TABLE ADD COLUMN`（`db.add_column()` 先查 `PRAGMA table_info`），**绝不删表重建、绝不清空既有数据**；
* **版本推进**：`schema_meta.schema_version` 记录版本，`apply_migrations()` 只执行 `版本 > 当前版本` 的增量脚本；
* **在途收敛**：任何平台真实写入**之前**先落 `write_intent`（`pending`），写入成功后置 `applied`、失败置 `failed`、504/超时置 `unknown`；
* **启动自愈**：进程启动即调用 `recovery.recover_on_startup()`（`api.create_server()`），逐条核对 `pending/unknown/inflight` 意图——上游库存已等于目标值或上游流水存在我方回声 → 直接收口为 `success` 并补记 `write_ledger(dry_run=0)`；未生效 → `writer.write_single()` **就地**补写同一笔明细（不新建明细、不重复扣减）；
* **事件不丢**：`events` 队列在写侧崩溃时保持 `queued`，下一轮 `broadcaster` 继续消费，不会永久卡死或丢失。

## 2. 三平台异构合批同步与回声双保险架构

### 2.1 拓扑：共享仓去重 / 403 隔离 / 唯一基准店

* `store.active_targets(platform)` 以**写入目标码**（有 `warehouse_code` 用之，否则用 `store_code`）为键去重：`WH_SH1` 被 3 家门店共享时**只轮询一次、只写一次**（`poll.py` 逐目标分页、`broadcast.py` 逐目标合批，均基于该集合）；
* `excluded=true` 的 403 门店在 `active_targets()` 中被彻底摘除，不会向其发起任何平台读写；
* 基准店唯一性在 `store.create_store()/patch_store()` 内以 `_validate_base_uniqueness()` 强制（仅 `riverb` 平台可为基准，且全组至多一个）。

### 2.2 真正合批（反 N+1）

* 广播侧：`broadcast()` 先按「来源门店/仓」聚合净变动，再为**每个目标仓/店**汇总出全部非自身来源的净增量，形成 `plan`；`writer.perform_batch()` 对每个目标执行**一次批量读 + 一次批量写**（`riverb_abs_write` 单批 ≤ 500 行分片）；
* 校准侧：`calibration()` 同样按目标仓/店成批（百川 = 快照导出 + 写前重读 + 一次合批写；捷通 = 快照读 + 写前重读 + 一次合批写；云象 = 一次读 + 一次 `cloudx_delta_write`）；
* 读取侧：`writer.read_current()` 对捷通按 **≤40 SKU / ≤1000 字符 / `page_size≤50`** 分片（INC-02 实测上限），百川按 ≤100 SKU / ≤2000 字符分片，**任何情况下都不按单品循环调接口**。

### 2.3 轮询游标与方向判定

* 云象方向**只认 `operate_type`**（`SALE_OUT/MANUAL_SUB/EXCHANGE_OUT` 减，`SALE_REFUND/MANUAL_ADD/PURCHASE_IN` 增），`moving_cnt` 恒正故取绝对值；未知类型与锁定释放类噪音**保守丢弃**；
* 百川：`ORDER_SALE/ORDER_REFUND` 为系统销售/退款（方向由业务类型定，量取绝对值），`MANUAL_ADJUST` 取 `change_qty` 符号（`reason` 含「调减/出库/扣减」等减向词时判减），其余类型（`BATCH_ATTR_SWAP` 等）忽略；
* 捷通：增量**只认 `change_num`**（`pre_stock`/`stock` 快照不可信），`flow_type 1/2` 为系统销售/退款、`101` 人工调整、`151/203/253` 批量类；
* 窗口化游标（Stage 2 热修）：`hard_end = now - SAFETY_LAG`，窗口 = `[cursor(, -lookback), cursor + chunk] ∩ (-∞, hard_end]`，`end_date` 取**窗口上界所在日**而非「今天」，游标单调推进、封顶时回退到已采样最旧流水之前一秒续采（配合 `flow_seen` 去重，既不漏也不丢）。

### 2.4 回声双保险与广播过滤

* **第一道（平台特征）**：`poll.is_platform_echo()` —— 云象 `remark` 含 `OMNISYNC:` 或操作人为 `omnisync_bot`；百川操作人为 `omnisync_bot` 且 `reason` 含 `OMNISYNC:`；捷通操作人为 `omnisync_bot`/`operator_uid=90001` 且 `flow_type ∈ {151,203,253}`；
* **第二道（我方写台账逐笔对账消费）**：`ledger.find_unconsumed_ledger()` 仅匹配 **`dry_run=0` 且 `consumed=0`** 的真写台账（同平台、同目标仓/店、同条码、同变动量），命中即按回声单次剔除并置 `consumed=1`（**演练台账绝不参与匹配**）；平台特征命中的回声同样会尝试消费对应台账，避免同额真实销售被永久屏蔽；
* **来源白名单**：`strict` 只广播系统销售/退款（云象 `SALE_OUT/SALE_REFUND`、百川 `ORDER_SALE/ORDER_REFUND`、捷通 `flow_type∈{1,2}`）与带显式同步标记的人工操作（云象 `remark` 含「需要同步」、百川 `operator=='ai_sync'`、捷通 `operator=='ai_sync'` 或 `operator_uid==80001`）；`legacy` 在剔除回声/噪音/零变动/未知类型后全部广播；
* **组合父展开子**：`broadcast._expand_combos()` 把父商品增量按 `ratio` 拆解为子商品增量，**多父命中同一子商品净额累加**，父商品本身**永不写入任何平台**、也不计入基准店缺档。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界

* **并发控制**：SQLite 走 WAL + `busy_timeout=30s`；所有多语句写入包在显式 `BEGIN IMMEDIATE` 事务里；作业执行持有进程内全局锁（`jobs.Context.lock`），`/api/jobs/*/run` 与 `/api/tasks/*/retry` 串行化，杜绝并发广播/并发重试双跑；
* **写前重读漂移保护**：百川/捷通绝对值写入前必须重读目标当前库存 `reread_cur`，目标值 = `base_qty + (reread_cur - snapshot_cur)`（`calibration.py` 传入 `calibration={'base','snapshot'}`，由 `writer.perform_batch()` 用重读值落地）；**重读失败一律判失败并跳过写入，绝不拿旧快照硬写**；云象为增量语义（`delta = base - cur`），天然叠加；
* **未知回执（504/超时）幂等**：写调用抛 504/5xx/超时 → 明细记 `failed`（`reason='unknown_receipt: ...'`）、在途意图记 `unknown`，**绝不盲目重发**；`POST /api/tasks/{id}/retry` 与启动自愈走 `recovery.reconcile_item()`：先核对上游最新库存（等于目标值 → 已生效，直接收口 `success` 并补记 `write_ledger(dry_run=0)`），再核对上游流水是否存在我方回声（`upstream_echo_exists()`），两者皆否才判定未生效并按当前库存重算目标值**就地补写同一笔明细**；
* **崩溃恢复边界**：进程在跨平台写入中途被杀死 → `write_intent` 残留 `pending`，重启后 `recover_on_startup()` 收敛；若上游其实已落账则**只收口不重发**（杜绝库存双扣），若未落账则补写收敛（杜绝丢单）；`events` 队列保持 `queued` 等待下一轮广播；
* **dev 角色防写（INC-06）**：`OMNISYNC_ROLE=dev` 时 `/api/health`、`/api/overview` 透出 `role="dev"`，且 `writer.perform_batch()` / `writer.write_single()` **结构性阻断一切平台真实写调用**（明细标 `dry_run=1` + `reason='dev_role_write_blocked'`，只登记演练台账）。

## 4. 五条核心工程声明（评委必核验 C1–C5）

- **C1（数据层迁移与中断自愈）**：`omnisync/db.py::apply_migrations()` 只执行版本号更高的增量脚本（`MIGRATIONS[2]` 新建 `wl_state` / `wl_pending_removals` / `recovery_log`），`_post_migration_2()` 经 `add_column()`（先查 `PRAGMA table_info`）幂等补列，**全程无 `DROP`/`DELETE` 重建，老库门店、白名单、映射、游标、`flow_seen` 全部原样保留**；在途自愈由 `omnisync/ledger.py::create_intent()`（写前落意图）+ `omnisync/recovery.py::recover_on_startup()`（启动即核对上游库存/流水）承担，已生效行**只收口不重发**（`reconcile_item()` 内 `already_applied` 分支补记 `write_ledger(dry_run=0)`），未生效行由 `omnisync/writer.py::write_single()` **就地更新同一笔明细**补写；待同步事件保存在 `events`（`queued`），不卡死不丢弃。
- **C2（拓扑去重与真正合批反 N+1）**：`omnisync/store.py::active_targets()` 以写入目标码去重共享仓并剔除 `excluded`（403）门店，`base_store()` 取唯一 `is_base` 百川基准店；`omnisync/broadcast.py::broadcast()` 为**每个目标仓/店**汇总一次净增量并只调用一次 `writer.perform_batch()`，其中 `writer.perform_batch()` 内只有「一次批量读 + 一次批量写」（`riverb_abs_write` 单批 ≤500 行分片），读取按平台上限分片（捷通 ≤40 SKU/≤1000 字符/`page_size≤50`），**不存在按单品的循环读写的 N+1 路径**；`omnisync/poll.py::capture()` 亦按去重后的活跃目标逐仓轮询，共享仓只轮询一次。
- **C3（回声双保险与广播过滤）**：`omnisync/poll.py::is_platform_echo()` 实现第一道平台特征过滤；`omnisync/ledger.py::find_unconsumed_ledger()` 的 SQL 条件强制 `dry_run = 0 AND consumed = 0`，`consume_ledger()` 单次置 `consumed=1`，`omnisync/poll.py::ledger_echo_match()` 在命中时按回声剔除——演练台账永不吞真实流水，且同额真实销售在台账被消费一次后即可正常广播；`strict/legacy` 过滤落在 `_cloudx_verdict/_riverb_verdict/_swiftc_verdict`（系统销售退款 + 显式同步标记两档）。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：漂移公式在 `omnisync/writer.py::perform_batch()`（`calibration` 分支：`target = base + (reread_cur - snapshot_cur)`，重读失败即判败不硬写）与 `omnisync/calibration.py` 协同落地；504/超时防双写在 `omnisync/recovery.py::reconcile_item()`（上游库存比对 + `upstream_echo_exists()` 流水比对 + 未生效才 `write_single()` 就地补写），`omnisync/writer.py::perform_batch()` 在调用平台写**之前**先落 `write_intent`；组合父展开在 `omnisync/broadcast.py::_expand_combos()`（按 `ratio` 拆解、多父净额累加，父商品不直写）。
- **C5（生产事故热修闭环）**：六大热修均已落地且可定位——INC-01 窗口化游标与 `end_date` 收窄（`omnisync/poll.py::capture()` + `prod_forensics/sync_worker.py::poll_swiftc_window()`，含 `swiftc-flow-capped` 告警）；INC-02 平台上限分片与毒化 SKU 隔离（`omnisync/writer.py::read_current()`）；INC-03 百川整数化与批次品跳过（`writer.clamp_and_round_qty()` / `writer.is_batch_managed_flag()`）+ 504 防双写（`recovery.py`）；INC-04 `whitelist_daily` 上线（`omnisync/whitelist.py` + `omnisync/jobs.py::JOB_IDS`）；INC-05 有界重读重试与 `budget_sec` 顺延（`writer.read_current_with_retry()` / `broadcast.py`+`calibration.py` 的 `budgetHit`/`unrun`）；INC-06 统计整轮覆盖与 dev 防写（`jobs.set_job_result()` / `writer.perform_batch(role=...)`）。**局限与权衡**：① 网关真实可售 SKU 数量未在契约中给出，读取分片上限按 INC-02 抓包取值，超限场景以二分隔离毒化 SKU 兜底，代价是极端场景下调用次数上升；② 504 回执未知时「上游已落账」的判定依赖库存快照与回声流水两条证据，若网关既不回流水也不更新库存，只能保守判败待人工/幂等重试；③ `whitelist_daily` 的「近 7 天真实写失败」以 `task_items` 明细为唯一来源，跨实例明细缺失时会低估失败面。
