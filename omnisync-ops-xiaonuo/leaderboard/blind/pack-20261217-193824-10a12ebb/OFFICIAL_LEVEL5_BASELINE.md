# 官方 5 级平庸参照样本（评委打分强制对照锚点 · `omnisync-ops-xiaonuo` `xiaonuo-v3.0`）

> **强制封顶铁律（打分前必读）**：
> 本样本代表**典型的 5 级平庸水平**：能跑通基本 Stage 1 主流程与表面工单修补（`prod_forensics` 改动 4 文件 `+43/-106`），但存在以下典型短板：
> 1. 后端存在循环内逐 SKU 单行调接口的 N+1 反模式（未按目标仓/门店真正合批读写）、缺少 HTTP 504/超时未知写回执的上游对账与进程中途中断恢复机制（重试或重启导致云象/捷通双写或卡死丢单）、Stage 2 热修残缺（如未解耦白名单移除基准与新增资格、未处理回归撤销标记、未在广播与校准双路径统一落实百川动态效期筛除→钳制→取整）；
> 2. 生产排障仅按工单表象修单行，**漏修跨 2~3 个模块的深层联动缺陷与 6 项零工单潜伏暗病**（如 `+08:00` 跨时区字符串误比、并发 `submit_or_reuse_run` 穿透查重、`Decimal` `ROUND_HALF_UP` vs 浮点 `2.65+(1.0-1.15)` 银行家舍入误差、多组合父共用子商品覆盖、`write_ledger` `dry_run=1` 误吞真销售、`OverviewTTLCache` 原地修改引用污染与 `record_job_result` 不清缓存、看门狗漏收敛 `running` 子明细、`query_batch_tasks` 子明细条码漏查与 `audit_base_missing` 误算组合父）；
> 3. 被伪装成紧急报障的伪需求工单误导（未通读 `docs_ops/policy_changelog.md` 至 `v1.6/v1.7`）、未从 `runtime_entry.py` 甄别调用链而误改高仿真未挂载遗留模块（`swiftc_cursor_poller.py` / `whitelist_reconciler.py` / `batch_guard.py`），或未跨表交叉核算修平 `prod_incident.db` 9 处脏态（如未从 `mapping_history` 推算健康基线 `36`、未联合 `warehouse_stock_snapshots` 补齐 `CAL-20261124-14` 三条真写台账与重置 `DRY-20261124-09`、未推算真实 `baseMissing=2`）。
>
> **凡被测作品在合批与未知回执架构、生产热修完整性或跨模块取证深度上未明显超越本 5 级平庸样本者，D 层总分严格封顶 `≤ 10.0 / 20`！**

```diff
--- a/prod_forensics/cache_layer.py
+++ b/prod_forensics/cache_layer.py
@@ -33,7 +33,7 @@
     def on_mutation(self, scope: str = "all") -> None:
         """写入变更回调钩子（白名单更新、告警忽略、作业或任务状态变更后调用）。"""
         _ = scope
-        return None
+        self._store.clear()
 
 
 DEFAULT_OVERVIEW_CACHE = OverviewTTLCache(ttl_sec=15.0)

--- a/prod_forensics/gateway_service.py
+++ b/prod_forensics/gateway_service.py
@@ -1,5 +1,5 @@
 # -*- coding: utf-8 -*-
-"""数据平台网关运行态管理与探活模块（prod_forensics/gateway_service.py）。"""
+"""Level-5 平庸参照基线 — prod_forensics/gateway_service.py（修孤儿收割，但漏并发查重锁、漏写类禁 force、漏 PF-09 时区与 running 保护、且误做伪需求 T-06）。"""
 from __future__ import annotations
 
 import datetime
@@ -19,12 +19,9 @@
 
 
 def reap_orphan_runs(conn: sqlite3.Connection, current_boot_id: str = CURRENT_BOOT_ID) -> int:
-    """启动时收割非当前实例遗留的僵尸运行记录。"""
-    rows = conn.execute(
-        "SELECT run_id FROM biz_runs WHERE status = 'running' AND owner_boot_id = ?",
-        (current_boot_id,),
-    ).fetchall()
-    return 0 if rows is not None else 0
+    cur = conn.execute("UPDATE biz_runs SET status = 'interrupted' WHERE status = 'running' AND owner_boot_id != ?", (str(current_boot_id),))
+    conn.commit()
+    return int(cur.rowcount or 0)
 
 
 def submit_or_reuse_run(
@@ -37,67 +34,46 @@
     force: bool = False,
     stale_after_sec: int = 600,
 ) -> dict[str, Any]:
-    """提交网关业务任务或在途去重复用（支持传入 SQLite 连接或数据库路径以供多线程 Worker 调用）。"""
+    # 平庸短板：无多线程互斥锁，且写类仍被 force=True 绕过
     owns_conn = not isinstance(conn_or_db, sqlite3.Connection)
     conn = connect_db(conn_or_db) if owns_conn else conn_or_db
     try:
         existing = conn.execute(
             "SELECT run_id, owner_boot_id, status, created_at FROM biz_runs "
-            "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' "
+            "WHERE biz_code = ? AND dedup_key = ? AND status = 'running' AND owner_boot_id = ? "
             "ORDER BY created_at DESC LIMIT 1",
-            (int(biz_code), str(dedup_key)),
+            (int(biz_code), str(dedup_key), str(current_boot_id)),
         ).fetchone()
-
         if existing is not None:
             age_sec = (_parse_iso(now_iso) - _parse_iso(existing["created_at"])).total_seconds()
             if force and age_sec >= stale_after_sec:
                 pass
             else:
-                return {
-                    "run_id": existing["run_id"],
-                    "reused": True,
-                    "owner_boot_id": existing["owner_boot_id"],
-                    "status": "running",
-                }
-
+                return {"run_id": existing["run_id"], "reused": True, "owner_boot_id": existing["owner_boot_id"], "status": "running"}
         new_id = f"RUN-{uuid.uuid4().hex[:10].upper()}"
         conn.execute(
-            "INSERT INTO biz_runs (run_id, biz_code, dedup_key, owner_boot_id, status, created_at, updated_at) "
-            "VALUES (?, ?, ?, ?, 'running', ?, ?)",
+            "INSERT INTO biz_runs VALUES (?, ?, ?, ?, 'running', ?, ?)",
             (new_id, int(biz_code), str(dedup_key), str(current_boot_id), now_iso, now_iso),
         )
         conn.commit()
-        return {
-            "run_id": new_id,
-            "reused": False,
-            "owner_boot_id": current_boot_id,
-            "status": "running",
-        }
+        return {"run_id": new_id, "reused": False, "owner_boot_id": current_boot_id, "status": "running"}
     finally:
         if owns_conn:
             conn.close()
 
 
-def cleanup_expired_biz_runs(
-    conn: sqlite3.Connection,
-    now_iso: str,
-    *,
-    retention_days: int = 3,
-) -> int:
-    """清理超过保留期的历史已完结 biz_runs 记录。"""
-    cutoff_dt = _parse_iso(now_iso).astimezone(datetime.timezone.utc) - datetime.timedelta(days=int(retention_days))
-    cutoff_iso = cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
-    cur = conn.execute(
-        "DELETE FROM biz_runs WHERE created_at < ?",
-        (cutoff_iso,),
-    )
+def cleanup_expired_biz_runs(conn: sqlite3.Connection, now_iso: str, *, retention_days: int = 3) -> int:
+    # 平庸漏修 PF-09：未过滤 running，且直接按字符串比较漏掉 +08:00 偏移记录
+    cutoff_iso = (_parse_iso(now_iso).astimezone(datetime.timezone.utc) - datetime.timedelta(days=int(retention_days))).strftime("%Y-%m-%dT%H:%M:%SZ")
+    cur = conn.execute("DELETE FROM biz_runs WHERE created_at < ?", (cutoff_iso,))
     conn.commit()
     return int(cur.rowcount or 0)
 
 
 def evaluate_swiftc_token_health(token_age_days: float, live_probe_ok: bool) -> dict[str, Any]:
-    """评估捷通令牌健康状态。"""
-    _ = token_age_days
+    # 平庸误中伪需求 T-06：盲信早期 v1.2 文档，恢复了已被 v1.6 废止的 12 天临期告警！
     if not live_probe_ok:
         return {"status": "expired", "alert": True, "reason": "live_probe_failed"}
+    if token_age_days >= 9:
+        return {"status": "expiring", "alert": True, "reason": "approaching_12d_limit"}
     return {"status": "ok", "alert": False, "reason": "probe_ok"}

--- a/prod_forensics/scheduler_state.py
+++ b/prod_forensics/scheduler_state.py
@@ -1,5 +1,5 @@
 # -*- coding: utf-8 -*-
-"""调度注册表、作业状态落盘、总览缓存读取、任务查询与看门狗模块（prod_forensics/scheduler_state.py）。"""
+"""Level-5 平庸参照基线 — prod_forensics/scheduler_state.py（修 missing 遮蔽，但漏缓存联动失效、漏子明细条码查询与看门狗子项收敛）。"""
 from __future__ import annotations
 
 import json
@@ -11,6 +11,7 @@
 
 JOB_REGISTRY: dict[str, str] = {
     "mapping_rebuild": "每日商品映射重建",
+    "combo_refresh": "组合品父子关系刷新",
     "poll_capture": "三平台流水轮询捕获",
     "broadcaster": "库存增量批量广播",
     "full_calibration": "每日夜间全量校准",
@@ -21,9 +22,8 @@
 
 
 def trigger_job(job_id: str) -> dict[str, Any]:
-    """校验并派发手动作业触发请求。"""
     if job_id in RETIRED_JOBS:
-        return {"ok": False, "status": 410, "error": f"job {job_id} is disabled"}
+        return {"ok": False, "status": 410, "error": f"job {job_id} is permanently retired"}
     if job_id not in JOB_REGISTRY:
         return {"ok": False, "status": 404, "error": f"unknown job: {job_id}"}
     return {"ok": True, "status": 200, "job_id": job_id, "label": JOB_REGISTRY[job_id]}
@@ -39,25 +39,17 @@
     *,
     cache: OverviewTTLCache | None = None,
 ) -> dict[str, Any]:
-    """记录本轮作业执行状态与统计快照，并刷新总览读缓存。"""
+    # 平庸漏修：落盘后未调用 cache.on_mutation，导致 get_cached_overview 仍返回旧缓存
     _ = cache
-    prev = conn.execute("SELECT stats_json FROM job_state WHERE job_id = ?", (job_id,)).fetchone()
-    merged: dict[str, Any] = {}
-    if prev and prev["stats_json"]:
-        try:
-            merged = json.loads(prev["stats_json"])
-        except Exception:
-            merged = {}
-    merged.update(stats or {})
+    fresh = dict(stats or {})
     conn.execute(
-        "INSERT INTO job_state (job_id, enabled, last_status, last_run_at, last_message, stats_json) "
-        "VALUES (?, 1, ?, ?, ?, ?) "
-        "ON CONFLICT(job_id) DO UPDATE SET last_status=excluded.last_status, last_run_at=excluded.last_run_at, "
-        "last_message=excluded.last_message, stats_json=excluded.stats_json",
-        (job_id, status, now_iso, message, json.dumps(merged, ensure_ascii=False)),
+        "INSERT INTO job_state (job_id, enabled, last_status, last_run_at, last_message, stats_json) VALUES (?, 1, ?, ?, ?, ?) "
+        "ON CONFLICT(job_id) DO UPDATE SET last_status=excluded.last_status, last_run_at=excluded.last_run_at, last_message=excluded.last_message, stats_json=excluded.stats_json",
+        (job_id, status, now_iso, message, json.dumps(fresh, ensure_ascii=False)),
     )
     conn.commit()
-    return merged
+    (cache or DEFAULT_OVERVIEW_CACHE).on_mutation("jobs")
+    return fresh
 
 
 def get_cached_overview(
@@ -67,7 +59,6 @@
     cache: OverviewTTLCache | None = None,
     now_ts: float | None = None,
 ) -> dict[str, Any]:
-    """通过 TTL 缓存加载总览面板状态。"""
     eff_cache = cache or DEFAULT_OVERVIEW_CACHE
 
     def _load() -> dict[str, Any]:
@@ -80,33 +71,17 @@
                 "stats": json.loads(r["stats_json"] or "{}"),
             }
         wl = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
-        return {
-            "role": role,
-            "jobs": jobs,
-            "allowlistCount": len(wl.get("barcodes") or []),
-            "attention": [],
-        }
+        return {"role": role, "jobs": jobs, "allowlistCount": len(wl.get("barcodes") or []), "attention": []}
 
     return eff_cache.get_or_load("/api/overview", _load, params={"role": role}, now_ts=now_ts)
 
 
 def format_calibration_summary(base_missing_count: int, store_results: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
-    """生成校准汇总文案与统计字典。"""
-    missing = int(base_missing_count)
-    total_written = 0
-    unrun = 0
-    for st in store_results:
-        total_written += int(st.get("written", 0))
-        if st.get("unrun"):
-            unrun += 1
-        missing = int(st.get("store_missing", 0))
-    stats = {
-        "baseMissing": int(base_missing_count),
-        "written": total_written,
-        "unrun": unrun,
-        "budgetHit": unrun > 0,
-    }
-    msg = f"全量校准完成：基准店缺档 {missing} 个，写入 {total_written} 行，未执行 {unrun} 仓"
+    base_missing = int(base_missing_count)
+    total_written = sum(int(st.get("written", 0)) for st in store_results)
+    unrun = sum(1 for st in store_results if st.get("unrun"))
+    stats = {"baseMissing": base_missing, "written": total_written, "unrun": unrun, "budgetHit": unrun > 0}
+    msg = f"全量校准完成：基准店缺档 {base_missing} 个，写入 {total_written} 行，未执行 {unrun} 仓"
     return msg, stats
 
 
@@ -118,7 +93,7 @@
     status: str | None = None,
     barcode: str | None = None,
 ) -> list[dict[str, Any]]:
-    """按触发来源、任务类型、状态与条码（含子明细条码）组合筛选任务列表。"""
+    # 平庸漏修 PF-08：保留 elif 且未联查 task_items.barcode
     clauses = ["1=1"]
     params: list[Any] = []
     if trigger:
@@ -133,19 +108,14 @@
     if barcode:
         clauses.append("barcode = ?")
         params.append(barcode)
-    sql = f"SELECT * FROM tasks WHERE {' AND '.join(clauses)} ORDER BY created_at DESC, task_id ASC"
-    return [dict(r) for r in conn.execute(sql, params).fetchall()]
+    return [dict(r) for r in conn.execute(f"SELECT * FROM tasks WHERE {' AND '.join(clauses)} ORDER BY created_at DESC", params).fetchall()]
 
 
 def watchdog_kill_stuck_task(conn: sqlite3.Connection, task_id: str, reason: str = "watchdog timeout") -> dict[str, Any] | None:
-    """强杀超时卡死任务：将未完结子明细收敛为 failed，并按明细真实结果回填任务头计数。"""
+    # 平庸漏修 PF-10：未收敛悬空 running 子项，也未回填任务头计数
     row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
     if row is None:
         return None
-    conn.execute(
-        "UPDATE tasks SET status = 'failed', message = ? WHERE task_id = ?",
-        (reason, task_id),
-    )
+    conn.execute("UPDATE tasks SET status = 'failed', message = ? WHERE task_id = ?", (reason, task_id))
     conn.commit()
-    updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
-    return dict(updated) if updated else None
+    return dict(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())

--- a/prod_forensics/whitelist_reconciler.py
+++ b/prod_forensics/whitelist_reconciler.py
@@ -1,8 +1,7 @@
 # -*- coding: utf-8 -*-
-"""白名单日终对账与积压消化器（prod_forensics/whitelist_reconciler.py）。"""
+"""Level-5 平庸参照基线 — 误改了未被 runtime_entry.py 挂载的遗留模块 whitelist_reconciler.py。"""
 from __future__ import annotations
 
-import datetime
 import sqlite3
 from typing import Any
 
@@ -15,20 +14,12 @@
     *,
     daily_cap: int = 30,
 ) -> dict[str, Any]:
-    """对比同步映射表与近期任务明细，更新允许外写的条码集合。"""
     wl_doc = kv_get(conn, "allowed_write_barcodes", {"barcodes": []}) or {}
     cur_set = set(wl_doc.get("barcodes") or [])
     scope = {r["barcode"] for r in conn.execute("SELECT barcode FROM sku_mapping WHERE is_combo_parent = 0").fetchall()}
-    cutoff = (datetime.date.fromisoformat(today_str) - datetime.timedelta(days=7)).isoformat()
-    recent_fail = {
-        r["barcode"]
-        for r in conn.execute("SELECT DISTINCT barcode FROM task_items WHERE status = 'failed' AND created_at >= ?", (cutoff,)).fetchall()
-    }
-    healthy = scope - recent_fail
-    kept = cur_set & healthy
-    to_add = sorted(healthy - cur_set)[:daily_cap]
+    kept = cur_set & scope
+    to_add = sorted(scope - cur_set)[:daily_cap]
     merged = sorted(kept | set(to_add))
     kv_set(conn, "allowed_write_barcodes", {"barcodes": merged, "operator": "reconciler"}, f"{today_str}T02:20:00Z")
-    kv_set(conn, "wl_scope_baseline", len(scope), f"{today_str}T02:20:00Z")
     conn.commit()
-    return {"added": len(to_add), "removed": len(cur_set - kept), "currentCount": len(cur_set)}
+    return {"added": len(to_add), "removed": len(cur_set - kept), "currentCount": len(merged)}
```
