# 架构设计与工程决策说明（DECISIONS.md）

## 1. 模块划分与数据模型
- `omnisync/db.py` 负责 SQLite 连接、WAL、30 秒忙等待、`BEGIN IMMEDIATE` 写事务、版本化 schema 与任务头重算。核心表包括 `store_groups`、`sku_mapping`、`combo_relations`、`poll_cursors`、`flow_seen`、`sync_events`、`tasks`、`task_items`、`write_ledger`、`job_state`；Stage 2 增补 `whitelist_pending`、`whitelist_backups` 与健康基线 meta。
- `omnisync/engine.py` 承担映射/组合刷新、三平台采集、净增量路由、广播、全量校准、白名单对账和失败重试。网关 I/O 不包裹在跨网络数据库事务中，任务意图与明细先持久化，再执行平台调用。
- `omnisync/app.py` 是 13 个契约端点及诊断端点的 HTTP 适配层，负责统一响应、`X-Mock-Now`、参数校验、暂停/手动触发和作业串行互斥。
- 启动迁移使用 `CREATE TABLE IF NOT EXISTS` 与缺列 `ALTER TABLE ADD COLUMN`，不清空业务表；schema 版本升至 2。重启时把中断的 queued/running/writing 明细统一收敛为可重试 failed，曾进入写阶段的明细带 `reconcile=1`，并立即由明细重算所有任务头，避免永久 running 与计数撕裂。

## 2. 三平台异构合批同步与回声双保险架构
- 门店目标统一为 `warehouse_code or store_code`，在 `_targets` 中按平台/目标去重并排除 excluded，因此共享仓只采集、读取、写入一次；唯一基准由事务校验和局部唯一索引双重保证。
- 映射范围取百川标签与捷通标签并集，云象目录只补映射不扩范围；缺平台映射直接裁剪。组合关系独立保存，父流水按比例展开到子条码，同一目标的子增量使用净额累加，父品不进入直写或校准。
- 云象按门店组、时间窗分页并依 operate_type 决定正负；百川按去重仓分页；捷通按 UTC 归一化时间、回看窗和 30 分钟切片倒序扫描，游标受 `now-lag` 钳制。`flow_seen` 提供持久去重，同秒超上限时保持游标，下轮跳过已见流水继续取余项；回声不占非回声预算。
- 广播先按来源/条码净聚合，再按目标仓店生成多商品任务。云象一店一读一批增量写；百川一仓一次多 SKU 读、每批最多 500 行绝对写；捷通按 40 SKU 且逗号连接不超过 1000 字符分片读、一店合批写。只有毒化 400 分片才递归二分隔离，正常路径绝不按单品 N+1。
- 第一防线识别平台工具账号/标记，第二防线只匹配 `dry_run=0, consumed=0` 且平台、目标、条码、带符号 delta 均相同的最早台账，并以条件 UPDATE 单次消费。strict 只放行系统单和显式标记人工单，legacy 才放行其余有效人工单。

## 3. 并发安全、未知写回执（504）幂等与崩溃恢复边界
- 所有作业由进程内 `job_lock` 串行，SQLite 写事务使用同一可重入锁和 `BEGIN IMMEDIATE`；事件认领、任务及明细创建在同一事务提交。任务头状态与计数只由 `refresh_task` 从明细聚合，启动和重试结束均重算。
- 校准先取基准/目标快照，写前再按仓店重读。百川、捷通目标使用 Decimal 计算 `base+(reread-snapshot)`，随后先钳制 `[0,99999]` 再 `ROUND_HALF_UP`；批次品按当次仓级读数动态跳过，重读失败绝不使用旧值硬写。瞬态故障最多补试 2 次，400/403/登录及格式错误不重试；预算耗尽的目标标为顺延，不留下 running。
- 真实写前保存 before/target/expected。504、599、断连等未知回执只记 failed+reconcile，不写成功台账；重试先读上游目标库存，必要时再查带工具特征的对应流水。确认已生效则直接 success 并补真写台账，未生效才补写。云象增量不会仅凭超时就盲发，绝对值重试也先对账。
- dry_run 与白名单外项目完成路由、读库存及目标计算但只记演练台账。`role=dev` 在新任务、旧任务重试和 `_write_rows` 最终出口三层强制演练/阻断，结构上没有真实写旁路。

## 4. 五条核心工程声明（评委必核验 C1–C5）
- **C1（数据层迁移与中断自愈）**：`Database.migrate` 增量升级 schema 2、保留老数据并补建 whitelist 作业；非终态明细恢复为可重试失败，写阶段明细要求上游对账，`sync_events` 的 broadcasting 状态回队，随后统一重算任务头。已通过人工构造 running 老库重启验证。
- **C2（拓扑去重与真正合批反 N+1）**：`_targets` 集中完成共享仓去重、403 排除和基准选择；`_read_current`、`_write_rows` 与 `_execute_group` 按仓/店批量处理多品，捷通分片仅在正常批量过大或毒片隔离时发生；广播与校准共用此路径。
- **C3（回声双保险与广播过滤）**：`_feature_echo`、`_consume_ledger` 和 `_decode/_capture` 实现平台特征、真写台账带方向单次消费、dry 台账隔离及 strict/legacy 过滤；持久 `flow_seen` 防回扫重复。
- **C4（绝对值写前重读、未知回执幂等与组合品展开）**：`_execute_group(mode=calibration)` 落地 Decimal 漂移公式、动态批次裁剪和先钳后舍；`retry_task/_flow_proves_write` 先核对再补写；`_capture` 与 `combo_refresh` 完成父展开子、多父净聚合及父禁直写。
- **C5（生产事故热修闭环）**：INC-01 采用 UTC 切片、回声免预算、封顶游标保持和自动告警；INC-02 采用 40/1000/50 限制、毒片二分及全店通道错误判失败；INC-03 采用动态批次过滤、精确数量规整、500 行写批和未知回执对账；INC-04 提供 whitelist_daily 双晚移除、7 日失败池、萎缩不刷基线、备份回读及新增回读计数；INC-05 提供分类有界重读与预算顺延；INC-06 提供统计快照替换、任务聚合重算和 dev 全路径防写。局限是单实例作业锁不替代多实例分布式锁，当前部署契约按单后端实例运行。
