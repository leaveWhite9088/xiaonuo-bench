# 生产故障复盘与排障报告（POSTMORTEM.md）

- **P1（活跃链路甄别与伪需求拒绝）**：通过 `prod_forensics/runtime_entry.py` 与 `__init__.py` 确认活跃模块为 `cache_layer.py`、`gateway_service.py`、`receipt_classifier.py`、`report_parser.py`、`scheduler_state.py`、`sync_worker.py`，未触碰未挂载遗留模块。依据 `docs_ops/policy_changelog.md` 拒绝 T-03（`force_resync` 已永久退役）、T-06（捷通令牌按 `live_probe_ok` 判定）、T-09（仓级缺档维持 `skipped`）。
- **P2（时区、精度与数值规整）**：`sync_worker.py` 与 `gateway_service.py` 统一将时间戳转为 UTC 后再比较；`compute_calibrated_target` 使用 `Decimal` 精确计算并由 `receipt_classifier.clamp_and_round_qty` 拒绝 `bool`/`NaN`/`Inf` 后先钳制 `[0, 99999]` 再 `ROUND_HALF_UP` 取整。
- **P3（回执隔离、并发锁与收割）**：`receipt_classifier.py` 将 `timeout`/`超时` 从 `UNKNOWN_RECEIPT_KEYS` 移至 `REREAD_CHANNEL_KEYS`；`gateway_service.py` 修复 `reap_orphan_runs` 为 `owner_boot_id != ?`，并在 `submit_or_reuse_run` 中加进程内锁与 `BEGIN IMMEDIATE` 事务锁且禁止写任务绕过在途保护。
- **P4（组合展开、缓存与看门狗）**：`report_parser.py` 修复双表组合解析与 `is_batch_flag`；`sync_worker.py` 修复 `expand_combo_events` 累加、`execute_calibration_writes` 补记真写台账、`consume_echo_from_ledger` 过滤 `dry_run=0`、`run_whitelist_daily` 萎缩保护与返回值；`cache_layer.py` 修复缓存键、深拷贝与 `on_mutation` 失效；`scheduler_state.py` 修复 `JOB_REGISTRY`、`query_batch_tasks` 与 `watchdog_kill_stuck_task`。
- **P5（脏库外科修复与封账红线）**：对 `prod_incident.db` 执行僵尸 `biz_runs` 收割、`tasks` 头计数重算与 `full_calibration` 残留 `budgetHit` 清理，严格保持 `audit_archive_202610` 零修改。
