# 架构与工程决策说明（DECISIONS.md）

- **C1（拓扑与映射范围）**：在 `omnisync/jobs.py` 中，`_active_targets` 按 `warehouse_code or store_code` 对共享仓去重且排除 `excluded=1` 门店；`run_mapping_rebuild` 以百川 tagged 与捷通 tagged 并集建立 `sku_mapping`，单次移出超阈值生成确定性 12 位 `ackRevision` 告警。
- **C2（轮询捕获与双保险回声）**：`run_poll_capture` 实现云象方向判定、百川逐仓分页、捷通 `hard_end = now - SAFETY_LAG_SEC` 钳制与回看窗及 `flow_seen` 去重；通过平台特征标记与 `write_ledger(dry_run=0, consumed=0)` 单次匹配消费实现双保险回声抑制；支持 `strict`/`legacy` 与组合父展开子。
- **C3（按仓/店合批与未知回执幂等）**：`run_broadcaster` 与 `run_full_calibration` 按 `(platform, target_code)` 合批调用 `cloudx_delta_write`、`riverb_read_stock` + `riverb_abs_write`（≤500 行）、`swiftc_bulk_read` + `swiftc_abs_write`，缺档标 `skipped`。`retry_task` 对 `unknown_receipt=1` 先核对上游库存再决定收口或补写。
- **C4（全量校准并发漂移保护）**：`run_full_calibration` 仅校准非组合父且在百川有映射的商品，写前重读 `reread_cur` 并按 `base_qty + (reread_cur - snapshot_cur)` 换算，重读失败 fail-safe 标 `failed` 并跳过写入。
- **C5（平滑迁移与并发收口）**：`omnisync/db.py` 使用 `CREATE TABLE IF NOT EXISTS` 与 `schema_meta` 版本化无损迁移，启动时将中断在途 `pending_events(status='processing')` 恢复为 `queued`。
