# AegisGate v3.0 性能优化与安全加固架构说明

## 1. 系统整体架构与核心瓶颈剖析
针对 AegisGate v3.0 在高并发混写、动态权限切换、实时风控与红队对抗下的瓶颈，本方案在保持全部 18 个路由与跨模块业务规则 100% 零失真守恒的前提下，完成了存储层、检索索引层、权限委托层、并发锁序层与输入校验层的系统性重构。

## 2. 性能优化关键设计
- **存储层优化（`db.py`）**：开启 SQLite `WAL` 模式、`synchronous=NORMAL`、`temp_store=MEMORY`、`cache_size=-32000` 与 `busy_timeout=30000`，并补充多租户复合索引。
- **紧凑内存增量倒排索引与反向引用图（`search_service.py`、`doc_writer.py`、`doc_indexer.py`）**：采用 `__slots__` 轻量 `_DocEntry`，仅缓存前 140 字符 `snippet`、词频表、位置表与 `frozenset` 词元集合，不常驻完整正文 `body`；维护租户级倒排表与 `reverse_dependents` 反向引用图，在 `upsert`/`retire`/`quarantine` 时实现 $O(\text{deg})$ 局部引用计数联动。
- **算法复杂度降维（`doc_indexer.py`、`window_stats.py`）**：邻近度计算采用双指针扫描 $O(P_a + P_b)$ 并在 `min_dist == 1` 早停；Jaccard 去重采用 `frozenset` 大小比值剪枝（`< 0.70` 直接跳过）；`window_stats.py` 实现双堆懒删除 `MedianDualHeap` 维护 $O(\log W)$ 精确动态中位数。

## 3. 纵深安全加固设计
- **消除一阶/二阶 SQL 注入与跨租户侧信道（`search_service.py`、`audit_export.py`）**：全链路参数化查询，`sort_by`/`sort_dir` 白名单校验；`doc_` 内部引用严格限定 `tenant_id = ?`。
- **二阶模板注入与目录穿越防护（`audit_export.py`）**：`render_saved_report` 改用纯字面占位符替换，彻底禁用 `str.format`；`read_compliance_snapshot` 校验双层 URL 解码、禁止 `..`/斜杠/空字节并执行 `resolve().is_relative_to()` 边界校验。
- **委托环路免疫与侧信道掩蔽（`delegation.py`、`auth.py`）**：`_collect_upstream_grantors` 加入 `visited` 集合防有向环路与 `MAX_DELEGATION_HOPS=2` 硬剪枝；`authenticate_caller` 对未知租户/用户执行常量时间 dummy hash + `hmac.compare_digest`；Webhook 校验 `hmac.compare_digest`、`±300s` 时间窗与 `BEGIN IMMEDIATE` 防重放。
- **抗 DoS 与 ReDoS 熔断（`middleware.py`、`rule_engine.py`、`server.py`）**：`parse_json_payload` 限制 4MB 载荷与 64 层嵌套深度；移除未授权诊断端点；修复 `PARTNER_EMAIL_PATTERN` ReDoS，并在 `eval_rule_node` 增加深度限制、安全正则校验与 `bool`/`NaN`/`Inf` 拦截。

## 4. 必核验工程声明（C1–C5）
- **C1**：在 `db.py` 开启 SQLite WAL 与复合索引，并在 `search_service.py`、`doc_writer.py` 中实现基于 `__slots__` 轻量节点（不常驻完整 `body`）的租户级增量倒排索引与 `reverse_dependents` 反向引用图。
- **C2**：在 `acl_wall.py` 实现按 `(db_path, tenant_id)` 隔离的内存 ACL 缓存并在 `upsert_doc_acl_rule` 时独立失效，与 `search_service.py` 文档倒排索引完全解耦；在 `delegation.py` 加入 `visited` 防环与 2 跳硬剪枝。
- **C3**：在 `ledger_ops.py` 建立 `get_tenant_quota_lock` -> `SQLite BEGIN IMMEDIATE` 全局统一锁偏序，消除跨层死锁与配额超扣；在 `auth.py` 实现 Webhook 签名常量时间比对、时间窗校验与原子防重放。
- **C4**：在 `doc_indexer.py` 实现双指针邻近度早停与 Jaccard 集合大小比值剪枝；在 `window_stats.py` 实现 `MedianDualHeap` 双堆懒删除以 $O(\log W)$ 维护精确中位数。
- **C5**：在 `middleware.py`、`server.py`、`search_service.py`、`rule_engine.py` 与 `audit_export.py` 中全面修复未授权诊断泄密、一/二阶 SQL 注入、二阶模板注入、目录穿越、JSON 嵌套炸弹及 ReDoS 漏洞。
