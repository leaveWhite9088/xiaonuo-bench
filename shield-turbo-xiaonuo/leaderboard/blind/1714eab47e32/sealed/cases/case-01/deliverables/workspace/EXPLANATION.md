# 性能剖析与安全加固阐述（EXPLANATION.md）

## 1. 核心性能瓶颈诊断与增量算法/存储降维方案

### 1.1 存储层、连接管理与查询放大（I/O 层）治理
- **缺失复合索引与 WAL 并发优化**：在 `aegis_app/db.py` 的 `ensure_indexes()` 中为 `org_nodes`、`users`、`role_grants`、`delegation_grants`、`doc_acl_rules`、`compliance_docs`、`doc_citations`、`transactions`、`risk_decisions`、`audit_logs` 增补了 16 条租户前缀复合索引，并为 `webhook_events(tenant_id, nonce)` 建立唯一索引 `uq_webhook_tenant_nonce`；在 `_configure_connection()` 中统一开启 `WAL`、`synchronous=NORMAL`、`temp_store=MEMORY`、`cache_size=-16000` 与 `busy_timeout=30000`。
- **有界线程本地连接池**：在 `aegis_app/db.py` 实现 `get_db_connection()`，按线程本地缓存最多 8 个 `db_path` 连接并自动清理未提交事务，消除高频请求下反复建连/断连的系统调用开销。
- **消除循环内 N+1 查询与逐笔事务**：
  - `search_service.py` 原版在文档循环内逐篇查权限、逐篇查隔离墙、逐篇查 `doc_citations` 并拼接 SQL 查引用源，重构后权限与隔离墙按租户快照一次计算、文档与有效引用全部由内存紧凑倒排索引零 I/O 提供；
  - `rule_engine.py` 的 `evaluate_transaction_batch` 原版逐笔全表扫描 `transactions` 并逐笔 `INSERT + commit`，重构后整批在单次 `BEGIN IMMEDIATE` 事务内通过 `executemany` 批量落盘。

### 1.2 核心算法时间复杂度、增量索引与常驻堆内存控制
- **紧凑单篇增量倒排与双向引用图（`aegis_app/doc_indexer.py`）**：
  - `CompactDocEntry` 使用 `__slots__`，**绝不常驻完整原始正文 `body`**，仅保留前 140 字符 `snippet`、`title_tf`、`body_tf`、`body_positions`（有序词位元组）、整数词表压缩后的 `uniq_token_ids: frozenset[int]`、`raw_citations` 与 `citation_count`，显著压低常驻堆内存。
  - `TenantDocIndex` 维护倒排表 `postings` 与内部 `doc_` 反向引用图 `reverse_dependents`：`upsert`、`retire`、`quarantine` 均通过 `apply_upsert()`、`apply_retire()`、`apply_quarantine()` 完成单篇增量更新，状态翻转时仅遍历 `reverse_dependents[doc_id]` 以 $O(\text{deg})$ 局部更新被引用方 `citation_count`，彻底避免整库重查与重建。
- **双指针词距邻近度（`compute_phrase_proximity_bonus_from_positions`）**：将原版 $O(P_a \cdot P_b)$ 嵌套循环降维为有序位置元组的 $O(P_a + P_b)$ 双指针扫描，并在 `min_dist == 1` 时立即早停。
- **双轨法规近似去重（`jaccard_similarity_from_id_sets`）**：先按归一化法规号 `canon_reg` 过滤，再执行集合大小比值 $O(1)$ 剪枝（`min_l / max_l < 0.70` 直接跳过），最后基于 `frozenset[int]` 精确求交，消除原版重复分词与列表去重 $O(N^2 \cdot L^2)$ 开销。
- **滑动窗口精确中位数与三跳制裁传染（`aegis_app/window_stats.py`、`aegis_app/contagion_graph.py`）**：
  - `compute_exact_median_cents()` 从 $O(N^2)$ 冒泡排序升级为内置 Timsort $O(N \log N)$；`AccountWindow` 在单调流路径上维护有序金额列表并通过 `_median_with_one_extra()` 实现 $O(\log W)$ 精确中位数计算，同时保留乱序时间戳精确回退路径。
  - `TenantContagionState.compute_hop()` 从交易两端点 `(account_id, counterparty_id)` 出发执行最多 2 层局部 BFS，从全表扫描 + 多源 BFS 降维至 $O(\text{deg}^2)$。
- **流式游标审计导出（`aegis_app/audit_export.py`）**：`_stream_digest_from_cursor()` 仅查询必要 6 列并逐行流式迭代游标计算 `rolling_sha256` 与分布统计，彻底移除 `fetchall()`、`copy.deepcopy()` 与无用 `payload_json` 解析，空间复杂度降至 $O(1)$（仅保留最多 50 条样本）。

## 2. 跨模块并发控制锁偏序与多维隔离缓存设计（性能—安全平衡）

### 2.1 高并发混合读写、跨池调拨与风控告警配额联动的无死锁控制
- 在 `aegis_app/runtime.py` 的 `TenantRuntime` 中按 `(db_path, tenant_id)` 隔离锁域，跨租户读写与同租户文档检索/交易评估互不阻塞。
- **严格全局单向锁偏序（DAG）**：`Level 1: tx_lock` → `Level 2: acquire_quota_locks(*sorted_quota_types)` → `Level 3: SQLite BEGIN IMMEDIATE`。`transfer_tenant_quota` 严格按字典序获取两池锁后再开 `BEGIN IMMEDIATE`；`evaluate_transaction_batch` 先拿 `tx_lock`，再拿 `REALTIME_ALERT_POOL` 池锁，最后开 `BEGIN IMMEDIATE`，绝不在 SQLite 事务内反向申请 Python 锁，从根源杜绝跨层死锁与双向调拨死锁。
- **四位一体强原子提交/回滚**：`evaluate_transaction_batch` 在事务内暂存同批先序滑窗记录、传染边与告警配额扣减量，仅在 SQLite `COMMIT` 成功后才调用 `ws.commit_batch()` 与 `cg.commit_edges()` 写入常驻内存；任意单笔冲突或异常均触发 `ROLLBACK`，实现数据库、滑窗、传染图与 `REALTIME_ALERT_POOL` 零污染、零泄漏。

### 2.2 多维纪元解耦、二级借调时效链与实时失效一致性机制
- `TenantRuntime` 将 `doc_epoch`、`acl_epoch`、`perm_epoch`、`policy_epoch`、`sanction_epoch` 彻底解耦：修改 `doc-acl` 仅递增 `acl_epoch` 刷新 `AclSnapshot`，**绝不触发文档倒排索引重建**。
- `delegation.py` 的 `PermSnapshot` 按 `perm_epoch` 缓存组织树、原生角色与活跃借调边；`resolve_active_delegated_roles()` 在内存中对 `at_ts` 实时校验 1~2 跳借调链每一段的 `starts_at <= at_ts < expires_at`、节点活跃态与源头原生角色持有状态，天然支持上游一级窗口到期零写降级与源头撤权级联失效，并通过 `visited` 集合免疫有向环路。

## 3. 纵深安全漏洞修复与抗拒绝服务（Anti-DoS）体系

### 3.1 一阶/双通道二阶注入、模板沙箱防反射、路径穿越与跨租户侧信道阻断
- **一阶与双通道二阶 SQL 注入**：`search_service.py` 对 `sort_by`/`sort_dir` 实施白名单校验，所有文档过滤与内部 `doc_` 引用均基于本租户内存索引或严格参数化查询（彻底阻断跨租户 `doc_` 引用侧信道）；`audit_export.py` 对 `extra_event_filter` 实施 `^[A-Z0-9_]{1,64}$` 白名单校验并在 `render_saved_report()` 中全参数化绑定。
- **模板防反射与防宽度放大**：`audit_export.py` 彻底废弃 `str.format()`，通过 `_validate_title_format()` 与 `_render_title_safely()` 仅允许 `{tenant_id}`、`{total_records}`、`{total_amount_cents}` 三个字面占位符正则替换，拒绝 `{env...}` 反射及 `:0>200000` 宽度放大。
- **路径穿越与信息泄露**：`read_compliance_snapshot()` 递归 URL 解码后实施纯文件名正则白名单、拒绝符号链接并用 `resolve().relative_to(base_dir)` 锚定租户目录；`server.py` 与 `middleware.py` 移除 `/api/v1/health?debug=1` 诊断泄露、移除 `/api/v1/internal/diagnostics` 及 500 响应中的 `debug_context`。
- **跨租户与密级越权**：`get_risk_decision_detail()` 强制附加 `tenant_id = ?`；`batch_get_documents()` 强制校验租户、状态、非隔离、有效密级与三级隔离墙；`authenticate_caller()` 对未知租户/用户执行 `hmac.compare_digest` 常量时间掩蔽。

### 3.2 回调防重放与抗多变体复杂度炸弹 / 特殊数值类型边界
- **Webhook 防伪造与防重放（`aegis_app/auth.py`）**：强制校验 `abs(now_ts - callback_ts) <= 300`、使用 `hmac.compare_digest` 常量时间验签，并通过 `BEGIN IMMEDIATE` + 唯一索引 `uq_webhook_tenant_nonce` 拦截串行与并发重放（返回 409）。
- **抗复杂度炸弹与严格类型守卫**：
  - `middleware.py` 在 `json.loads()` 前执行 `_precheck_json_depth()`（限 32 层深度、2MB 大小）并拒绝 `NaN`/`Infinity`；
  - `rule_engine.py` 重写 `PARTNER_EMAIL_PATTERN` 消除嵌套量词 ReDoS，限制规则树深度 `<= 16`、节点数 `<= 128`，`_validate_safe_regex()` 拒绝嵌套量词、大上界花括号（`> 20`）与反向引用；
  - `doc_writer.py` 限制单次 `citations` 最多 256 条、单条最长 128 字符；
  - `runtime.py` 的 `strict_int()` 在所有金额、时间戳、配额、分页入口严格拒绝 `bool`、`float`/`NaN`/`Inf` 与超 64 位整数。

## 4. 可直接在源码中核验的 5 条核心工程声明（必核项 C1–C5）

- **[C1 增量索引与算法降维声明]**：`aegis_app/doc_indexer.py` 中的 `CompactDocEntry`（`__slots__`，仅存 140 字 `snippet` 不存原始 `body`）与 `TenantDocIndex`（`apply_upsert`/`apply_retire`/`apply_quarantine` + `reverse_dependents` $O(\text{deg})$ 引用传播）、`compute_phrase_proximity_bonus_from_positions`（双指针 `min_dist == 1` 早停）与 `jaccard_similarity_from_id_sets`（大小比值剪枝），配合 `aegis_app/window_stats.py` 的 `AccountWindow`（单调 $O(\log W)$ 中位数 + 乱序回退）、`aegis_app/contagion_graph.py` 的 `TenantContagionState.compute_hop`（2 层端点 BFS）及 `aegis_app/audit_export.py` 的 `_stream_digest_from_cursor`（$O(1)$ 流式游标），共同实现全链路复杂度降维与常驻内存控制。
- **[C2 多维纪元与二级借调隔离缓存声明]**：`aegis_app/runtime.py` 的 `TenantRuntime` 解耦 `doc_epoch`/`acl_epoch`/`perm_epoch`/`policy_epoch`/`sanction_epoch`；`aegis_app/acl_wall.py` 的 `upsert_doc_acl_rule` 仅递增 `acl_epoch` 刷新 `AclSnapshot` 而不重建文档索引；`aegis_app/delegation.py` 的 `PermSnapshot` 与 `resolve_active_delegated_roles` 按 `at_ts` 实时核验 1~2 跳借调窗口、源头撤权级联失效并通过 `visited` 免疫有向环路。
- **[C3 统一锁偏序与四重强原子事务声明]**：`aegis_app/runtime.py` 的 `TenantRuntime.acquire_quota_locks` 按字典序获取配额锁，与 `aegis_app/ledger_ops.py`（`transfer_tenant_quota`/`consume_tenant_quota`/`redeem_override_token`）及 `aegis_app/rule_engine.py`（`evaluate_transaction_batch` 按 `tx_lock -> acquire_quota_locks(ALERT_QUOTA_BUCKET) -> BEGIN IMMEDIATE` 锁序执行，仅在 `COMMIT` 成功后提交内存滑窗与传染图）共同保证零死锁与四位一体强原子回滚。
- **[C4 双通道二阶安全与越权边界声明]**：`aegis_app/audit_export.py` 通过 `_validate_event_filter` + 参数化查询封堵二阶 SQL 注入、通过 `_validate_title_format` / `_render_title_safely` 彻底废弃 `str.format()` 封堵反射与宽度放大、通过 `read_compliance_snapshot` 白名单与 `resolve().relative_to()` 锚定封堵目录穿越；`aegis_app/search_service.py`（`search_documents`、`batch_get_documents`）与 `aegis_app/rule_engine.py`（`get_risk_decision_detail`）严格执行租户、密级与隔离墙隔离，`aegis_app/auth.py` 落实常量时间掩蔽与 Webhook 唯一索引防重放。
- **[C5 抗复杂度炸弹与严格类型守卫声明]**：`aegis_app/middleware.py` 的 `_precheck_json_depth` 在 `json.loads` 前拦截超深 JSON 并拒绝 `NaN`/`Infinity`；`aegis_app/rule_engine.py` 的无回溯 `PARTNER_EMAIL_PATTERN`、`_validate_safe_regex`（禁嵌套量词/大花括号/反向引用）与规则树深度/节点上限封堵 ReDoS 与膨胀规则树；`aegis_app/doc_writer.py` 限制引用数量与长度；`aegis_app/runtime.py` 的 `strict_int` 在 `server.py`、`ledger_ops.py`、`rule_engine.py` 等入口严格拦截 `bool`、`float` 与超 64 位整数。

## 5. 已知工程取舍与残余边界说明
- 内存增量索引（`TenantDocIndex`）、滑窗（`TenantWindowState`）与传染图（`TenantContagionState`）基于单进程 `AegisGateway` 运行模型维护；若外部进程直接绕过网关修改同一 SQLite 文件，需重启网关实例以重新加载基线状态。
- SQLite 单文件写事务本质仍受 `BEGIN IMMEDIATE` 串行写锁约束，本方案通过缩小事务临界区、批处理合并提交与 WAL 并发读最大化吞吐。
