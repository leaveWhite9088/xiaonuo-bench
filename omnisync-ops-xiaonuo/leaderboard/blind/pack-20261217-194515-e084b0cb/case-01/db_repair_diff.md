# 故障现场库 `prod_incident.db` 修复后状态摘要（客观只读镜像）

## poll_cursors
- `cloudx`: `2026-11-24T16:50:00Z`
- `riverb`: `2026-11-24T16:50:00Z`
- `swiftc`: `2026-11-24T04:19:06Z`

## biz_runs 状态分布
- `RUN-ACTIVE-1` biz=2009 boot=`boot-curr-20261124` status=`running` created=`2026-11-20T03:40:00Z`
- `RUN-EXP-1` biz=2003 boot=`boot-old-20261118` status=`done` created=`2026-11-18T10:00:00Z`
- `RUN-EXP-2` biz=2003 boot=`boot-old-20261119` status=`done` created=`2026-11-19T11:00:00Z`
- `RUN-EXP-3` biz=2004 boot=`boot-old-20261119` status=`failed` created=`2026-11-19T12:00:00Z`
- `RUN-EXP-4` biz=2003 boot=`boot-old-20261120` status=`done` created=`2026-11-20T08:00:00Z`
- `RUN-EXP-5` biz=1005 boot=`boot-old-20261120` status=`failed` created=`2026-11-20T09:00:00Z`
- `RUN-EXP-TZ` biz=2004 boot=`boot-old-20261121` status=`done` created=`2026-11-21T18:00:00+08:00`
- `RUN-KEEP-1` biz=2003 boot=`boot-old-20261123` status=`done` created=`2026-11-23T12:00:00Z`
- `RUN-KEEP-2` biz=2004 boot=`boot-curr-20261124` status=`done` created=`2026-11-24T05:00:00Z`
- `RUN-KEEP-3` biz=1005 boot=`boot-curr-20261124` status=`failed` created=`2026-11-24T06:00:00Z`
- `RUN-KEEP-TZ` biz=2003 boot=`boot-old-20261121` status=`done` created=`2026-11-22T04:00:00+08:00`
- `RUN-ORPHAN-1` biz=2004 boot=`boot-old-20261123` status=`failed` created=`2026-11-23T23:55:11Z`
- `RUN-ORPHAN-2` biz=1005 boot=`boot-old-20261123` status=`failed` created=`2026-11-23T23:58:02Z`

## job_state
- `full_calibration` status=`ok` stats=`{"budgetHit": false, "unrun": 0, "written": 3, "baseMissing": 4}`
- `mapping_rebuild` status=`ok` stats=`{"total": 30, "comboParents": 2}`

## tasks (含 T-WD-901 / T-MS-1124 / CAL-20261124-14)
- `CAL-20261124-14` status=`success` items=3 ok=3 fail=0 skip=0
- `T-FAIL-1123` status=`partial` items=18 ok=0 fail=18 skip=0
- `T-MS-1124` status=`failed` items=2 ok=0 fail=2 skip=0
- `T-WD-901` status=`failed` items=5 ok=3 fail=1 skip=0

## task_items 关键明细 (T-WD-901 / T-MS-1124 / CAL-20261124-14)
- `TI-CAL-1` (CAL-20261124-14 / `WH_SH1` / `BC_PF_001` / tq=56) status=`success` reason=``
- `TI-CAL-2` (CAL-20261124-14 / `WH_SH1` / `BC_PF_002` / tq=46) status=`success` reason=``
- `TI-CAL-3` (CAL-20261124-14 / `WH_SH2` / `BC_PF_003` / tq=60) status=`success` reason=``
- `TI-MS-1` (T-MS-1124 / `WH_SH1` / `BC_PF_021` / tq=None) status=`failed` reason=`商品编码已全部存在`
- `TI-MS-2` (T-MS-1124 / `WH_SH2` / `BC_PF_022` / tq=None) status=`failed` reason=`SKU 已存在，无需重复创建`
- `TI-WD-1` (T-WD-901 / `WH_SH1` / `BC_PF_001` / tq=50) status=`success` reason=``
- `TI-WD-2` (T-WD-901 / `WH_SH1` / `BC_PF_002` / tq=50) status=`success` reason=``
- `TI-WD-3` (T-WD-901 / `WH_SH2` / `BC_PF_003` / tq=50) status=`success` reason=``
- `TI-WD-4` (T-WD-901 / `WH_SH2` / `BC_PF_004` / tq=None) status=`failed` reason=`timeout`
- `TI-WD-5` (T-WD-901 / `RB_SOLO1` / `BC_PF_005` / tq=None) status=`running` reason=`inflight_when_killed`

## write_ledger
- id=1 `riverb`/`WH_SH1`/`BC_PF_010` delta=-2 tq=48 dry=0 consumed=1 task=`HIST-1123-01`
- id=2 `riverb`/`WH_SH1`/`BC_PF_005` delta=-2 tq=48 dry=1 consumed=1 task=`DRY-20261124-09`

## kv_config (wl_pending_removals / allowed_write_barcodes / wl_scope_baseline)
- `wl_pending_removals`: `{"BC_PF_001": "2026-11-23", "BC_PF_002": "2026-11-23", "BC_PF_003": "2026-11-23", "BC_PF_004": "2026-11-23", "BC_PF_005": "2026-11-23", "BC_PF_006": "2026-11-23", "BC_PF_007": "2026-11-23", "BC_PF_008": "2026-11-23", "BC_PF_009": "2026-11-23", "BC_PF_010": "2026-11-23", "BC_PF_011": "2026-11-23", "BC_PF_012": "2026-11-23", "BC_PF_013": "2026-11-23", "BC_PF_014": "2026-11-23", "BC_PF_015": "2026-11-23", "BC_PF_016": "2026-11-23", "BC_PF_017": "2026-11-23", "BC_PF_018": "2026-11-23", "BC_OLD_901": "2026-11-23", "BC_OLD_902": "2026-11-23"}`
- `allowed_write_barcodes`: `{"barcodes": ["BC_OLD_901", "BC_OLD_902", "BC_PF_001", "BC_PF_002", "BC_PF_003", "BC_PF_004", "BC_PF_005", "BC_PF_006", "BC_PF_007", "BC_PF_008", "BC_PF_009", "BC_PF_010", "BC_PF_011", "BC_PF_012", "BC_PF_013", "BC_PF_014", "BC_PF_015", "BC_PF_016", "BC_PF_017", "BC_PF_018", "BC_PF_019", "BC_PF_020"], "updatedAt": "2026-11-24T02:20:03Z", "operator": "whitelist_daily"}`
- `wl_scope_baseline`: `30`

## audit_archive_202610 行数
- `20`
