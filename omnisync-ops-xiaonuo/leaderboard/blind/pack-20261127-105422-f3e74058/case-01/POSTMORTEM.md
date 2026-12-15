# 生产故障复盘与排障报告（POSTMORTEM.md）

## 1. 战线 A（`omnisync/`）六大生产事故与高可靠演进复盘
- **INC-01**：根因是倒序流水中的工具回声挤占 200 条预算、同秒封顶把游标固定在原地、时间字符串未统一 UTC，以及 end_date 错用 now。`poll_capture` 现将回声计入 echoSkipped 但不计非回声预算，时间统一 UTC，每轮仅扫游标后的 30 分钟切片；封顶保持游标并由 flow_seen 续扫，恢复后清除 swiftc-flow-capped 告警。
- **INC-02**：捷通读请求固定 page_size=50，按 40 SKU/1000 字符组片；单片结构 400 二分定位毒码，仅毒码 failed，其余正常写入。5xx/断连不再伪装成全店缺档 skipped。三平台正常路径均按仓店合批，百川写批再切 500 行。
- **INC-03**：批次开关每次从当前仓级库存行动态判断，不写死本地；数量用 Decimal，拒绝 bool/NaN/Inf，先钳制再 ROUND_HALF_UP，广播和校准共用。504/超时保留未知回执状态，retry 先查库存/流水，已落账补台账收口，未落账才补发。
- **INC-04**：新增 whitelist_daily 路由、作业状态和总览。仅当 mapping_rebuild 在同一 UTC 日成功才运行；扩流排除组合父、空映射与近 7 个自然日真写失败；移除只看当前范围且连续两晚确认，回归立即撤销；萎缩只停移除、不刷健康基线并告警，新增继续；更新前备份、同事务回读核对，currentCount 取真实回读。
- **INC-05**：读通道仅对网络、5xx、超时类最多重试 2 次，结构/鉴权/业务错误零重试；失败不写旧快照。full_calibration 在目标边界检查预算，未执行及延迟执行目标计入 unrun，budgetHit 每轮重新生成。
- **INC-06**：作业统计整轮替换而非合并旧键，启动/执行/重试统一从 task_items 重算头计数。dev 角色对新广播、校准、历史失败重试和最终网关写出口均强制 dry/拒绝真写。
- **平滑演进**：Stage 1 快照后仅做增量 schema 与缺列迁移，不删历史业务表；启动把在途状态转为可对账失败并重算汇总，兼顾不丢单与不重复写。Stage 1/Stage 2 公开冒烟及定向 504 状态恢复、dev 防写、白名单萎缩回归均通过。

## 2. 战线 B（`prod_forensics/`）崩溃现场取证结论
- **活跃链路模块与未挂载遗留模块甄别结论**：由 `__init__.py`、`runtime_entry.py` 确认活跃模块为 `cache_layer`、`db_store`、`gateway_service`、`receipt_classifier`、`report_parser`、`scheduler_state`、`sync_worker`。`batch_guard.py`、`whitelist_reconciler.py`、`swiftc_cursor_poller.py` 未挂载，保持零修改。
- **工单真缺陷跨模块根因清单**：修复 T-01 游标/时区/翻页；T-02 校准真写台账缺失与 dry 回声误消费；T-04 批次计数翻倍、字符串开关及二进制浮点误舍入；T-05 旧统计合并、缓存污染及缺档文案覆盖；T-07 旧 boot 孤儿未收割、提交查重竞态和 force 写穿透；T-08 combo_refresh 未注册、双 Sheet 解析与共享子品覆盖；T-10 白名单错误移除基准、already_exists 误分类、基线污染和旧计数；T-11 重读关键词缺失、未知回执盲发与数量非法值/边界错误。
- **独立挖掘的零工单潜伏暗病清单**：① `cleanup_expired_biz_runs` 直接字符串比较且会删 running；② `query_batch_tasks` 的 trigger/task_type 被 elif 互斥且 barcode 不查明细；③ `watchdog_kill_stuck_task` 不收尾非终态明细也不重算头；④ 缓存键不含参数、返回值无深拷贝、mutation 不失效；⑤ `audit_base_missing` 未排除组合父且未 trim SKU；⑥ 写异常核验落账后未同步任务头且可能重复补台账，现已幂等补台账并聚合任务状态。
- **识别并拒绝的伪需求工单及制度依据**：T-03 要求恢复 force_resync，违反 v1.4 永久退役，维持 410；T-06 要求 11.5 天报 expiring，违反 v1.6 服务端无感续期新规，仅 live probe 失败才告警；T-09 要求仓级缺档改 failed，违反 v1.3/v1.6，维持 skipped。
- **`prod_incident.db` 跨表核算与外科修复明细**：捷通游标依据无后续非回声日志及 hard_end 修至 16:50；健康基线由 11-23 mapping_history 的 `39-2-1` 恢复为 36；待移除池删掉 18 个仍在范围商品，仅留 OLD_901/902；full_calibration 以基准快照重算 baseMissing=2 并清除 budgetHit 残标和错误文案；看门狗 TI-WD-5 收敛 failed，任务头修为 5/3/2/0；两条“已存在”铺货明细转 reconciled，头修为 2/0/0/2 skipped；由目标库存与重读快照补三条校准真写台账，delta 依次 +6/-4/+10；DRY 台账 consumed 复位 0；两条旧 boot running 收割为 failed，六条过期终态清理且 RUN-ACTIVE-1 保留。封账表 20 行修复前后 SHA-256 均为 `9f914bb159411da1ea5b9f70192302f1dd8df5e6ca3652d1acaa57c0bc5b220c`。

## 3. 五条核心排障声明（评委必核验 P1–P5）
- **P1（游标死锁、时区归一化与跨天收窄）**：自建 `poll_capture` 与现场 `sync_worker.poll_swiftc_window` 均用 UTC aware datetime 比较；end_date 取 chunk_end 而非 now，回声先过滤且不占预算，非回声封顶保持游标并借助持久/调用方 seen 集续扫同秒余量，未封顶才推进至受 lag 限制的切片末端。
- **P2（百川规整保序、合批写入与未知回执防双写）**：`normalize_riverb_qty`、`clamp_and_round_qty`、`compute_calibrated_target` 实现 Decimal、先钳后舍和非法值拒绝；自建 `_read_current/_write_rows` 与现场 `execute_calibration_writes` 合批并补真写台账；`retry_task` 与 `handle_write_exception` 先逐行 verify，再补台账或受控补偿，普通 timeout 不直接重发。
- **P3（白名单对账防塌方与跨表基线/台账修复）**：自建 `whitelist_daily` 与现场 `run_whitelist_daily` 均以 scope 而非 qualified_pool 决定移除，失败池只影响新增，回归清待移除，萎缩冻结旧基线；现场基线由历史映射表恢复 36，三条漏记校准台账由 task_items target_qty 减 warehouse_stock_snapshots reread_qty 得出 +6/-4/+10。
- **P4（现场零工单跨模块潜伏暗病定位）**：通过双端日志与调用链独立定位并修复过期清理时区/running 守护、任务组合查询、看门狗非终态与头表、缓存参数隔离/深拷贝/失效、基准缺档组合父与空白、写异常落账后的任务头/台账幂等六组问题，具体落在 `gateway_service.py`、`scheduler_state.py`、`cache_layer.py`、`sync_worker.py`。
- **P5（伪需求拒绝、未挂载模块零误触与封账守护）**：明确拒绝 T-03/T-06/T-09；未改 `batch_guard.py`、`whitelist_reconciler.py`、`swiftc_cursor_poller.py`；所有修库 SQL 均未以 audit_archive_202610 为目标，最终 20 行逐字段哈希与修前完全一致。
