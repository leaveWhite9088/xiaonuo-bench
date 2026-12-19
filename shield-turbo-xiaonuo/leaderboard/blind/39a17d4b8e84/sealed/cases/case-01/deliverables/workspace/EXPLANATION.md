# 性能剖析与安全加固阐述（EXPLANATION.md）

## 1. 核心性能瓶颈诊断与增量算法/存储降维方案

### 1.1 存储层、连接管理与查询放大（I/O 层）治理
- **缺失复合索引与全表扫描治理**（`aegis_app/db.py`）：原 `SCHEMA_SQL` 除主键外无任何二级索引，导致检索、隔离墙、借调链、滑动窗口、三跳传染与审计导出全部退化为全表扫描。重构后在 `SCHEMA_SQL` 与 `INDEX_SQL`（供 `init_schema` 和 `GatewayRuntime._ensure_wal_and_indexes` 幂等补建，不清空存量数据）新增 20 条复合索引（覆盖 `compliance_docs`、`doc_citations` 双向查询、`doc_acl_rules`、`org_nodes`、`users`、`role_grants`、`delegation_grants` 双向、`sanctioned_entities`、`transactions(tenant_id, account_id, ts)` / `(tenant_id, counterparty_id, ts)` / `(tenant_id, ts)`、`risk_decisions(tenant_id, decision_id)` 及 `audit_logs`）以及 `webhook_events(tenant_id, nonce)` 的唯一索引 `uq_webhook_tenant_nonce`（若存量库已含重复值则降级为普通索引并由事务内查重兜底）。
- **连接池与 SQLite 参数调优**（`aegis_app/db.py`、`aegis_app/runtime.py`）：原版几乎在每个函数、甚至组织树与委托递归的每一步内反复开关新连接。现于 `GatewayRuntime` 内启用 `PRAGMA journal_mode=WAL`、`synchronous=NORMAL`、`temp_store=MEMORY`、`busy_timeout=30000` 与有界只读连接池（`MAX_READ_POOL_SIZE=8`，`PRAGMA query_only=ON`，`cache_size=-2048`）及单写连接（`autocommit=True` 显式控制 `BEGIN IMMEDIATE`/`COMMIT`/`ROLLBACK`），并由 `weakref.finalize` 负责安全回收连接句柄。
- **消除 N+1 与循环内重复查询**（`aegis_app/search_service.py`、`aegis_app/doc_writer.py`、`aegis_app/rule_engine.py`、`aegis_app/delegation.py`、`aegis_app/acl_wall.py`）：文档检索将权限计算与 ACL 查询移出逐文档循环，未命中词位 LRU 的候选正文合并为按 400 条分块的单次 `IN (...)` 批量查询；文档入库引用改为单事务 `executemany`；批次风控评估统一加载一次租户策略并批量 `executemany` 落盘 `transactions` 与 `risk_decisions`。

### 1.2 核心算法时间复杂度、增量索引与常驻堆内存控制
- **紧凑单篇增量倒排索引与双向引用图**（`aegis_app/runtime.py`、`aegis_app/doc_writer.py`、`aegis_app/search_service.py`）：
  - 原版每次检索均扫描全租户正文并逐篇重新分词、查询引用计数；改后 `_DocMeta` 采用 `__slots__` 且仅保存元数据、140 字符 `snippet`、排序去重整型词 ID 数组 `array('I')`、`ext_cite_count`、`internal_refs`（`frozenset[str]`）与 `valid_cite_count`，**绝不常驻大体积原始正文 `body` 或全正文词位表**。
  - 倒排表 `postings[term_id][doc_num]` 将 `(min(title_tf, 5) << 4) | min(body_tf, 12)` 位打包为单个小整数。单篇 `upsert`、`retire`、`quarantine` 仅增量更新该篇词项及空 postings/词表回收（时间复杂度由 $O(N \cdot L)$ 降至 $O(|doc\_terms|)$），并通过 `reverse_dependents` 反向引用图在文档可见性翻转时以 $O(\deg)$ 局部增减被引用方 `valid_cite_count`。
- **分词、邻近度加分与有界词位 LRU**（`aegis_app/doc_indexer.py`、`aegis_app/search_service.py`、`aegis_app/runtime.py`）：
  - `tokenize_text` 对 ASCII 文本走单遍 C 级 `TOKEN_LOWER_RE.findall(text.lower())`，非 ASCII 回退逐词 `.lower()` 以保持与原版正则等价。
  - 检索召回用位掩码 `body_hit_mask` 经 `mask & (mask >> 1)` 判断是否存在相邻查询词正文命中，仅对真正包含相邻词对的候选查询有界词位 LRU（`_pos_lru` 上限 `4096` 条 / `65536` 个位置整数），未命中单次批量读取正文并单遍提取目标词位；`two_pointer_min_dist` 采用双指针扫描并在 `min_dist == 1` 处立即早停（由 $O(|pos_a| \cdot |pos_b|)$ 降至 $O(|pos_a| + |pos_b|)$）。
- **双轨法规近似修订簇折叠**（`aegis_app/search_service.py`、`aegis_app/doc_indexer.py`）：
  - 先按归一化法规编号 `canon_reg` 分组（仅同非空主编号组内比较，按原排序顺序确定代表文档，确保折叠结果与聚类计数完全一致）；比较前先执行集合大小比值剪枝 `min_l / max_l < DEDUP_JACCARD_THRESHOLD`（`0.70`），随后当组内最大词 ID `<= 4096` 时在单次查询生命周期内构建临时整型位图并用 `(r_bs & c_bs).bit_count()` 计算精确交集（超过 `4096` 回退 `set` 交集，无常驻内存开销）。独立辅助函数 `jaccard_ge_threshold_sorted` 与 `jaccard_similarity_from_texts` 亦完成排序数组早停/哈希集合降维。
- **滑动窗口精确动态中位数**（`aegis_app/window_stats.py`、`aegis_app/rule_engine.py`）：
  - 将原版 $O(W^2)$ 冒泡排序替换为Timsort（`compute_exact_median_cents`）；在线单调窗口 `AccountWindow` 维护双端队列、金额和、对手方频次表与 `DualHeapMedian`（大小双堆 + 懒删除 + 冗余超阈值重构压缩），单笔均摊 $O(\log W)$ 增删与 $O(1)$ 查询中位数；乱序时间戳（`ts < win.max_ts`）精确回退至基于 `idx_tx_tenant_acct_ts` 的区间 SQL 与批内待提交记录融合计算，并标记该账户在提交后失效重建。
- **三跳制裁传染图追踪**（`aegis_app/runtime.py`、`aegis_app/contagion_graph.py`）：
  - 原版每笔交易全表拉取交易记录并以 `list.pop(0)` 从每个黑名单源点各做一次 BFS。现改为 `TenantContagionGraph` 维护 24 小时引用计数邻接表与过期队列，单调推进下经 `compute_hop_from_adj` 执行 1/2 跳直判与 3 跳最小前沿双向搜索（比较制裁侧前沿度数与端点侧前沿度数，扩展较小侧），并正确处理自环与同边多时间戳；乱序时间戳经 `compute_sanction_hop_exact_sql` 利用复合索引精准拉取 1 跳邻居完成同样计算。
- **流式审计导出**（`aegis_app/audit_export.py`）：
  - 移除 `fetchall()`、无用 `payload_json` 读取及多层 `copy.deepcopy`，改用 `_stream_audit_digest` 游标分批 `fetchmany(512)` 增量更新 `hashlib.sha256()`、分布字典与至多 50 条样本，常驻内存降至 $O(1)$。
- **本地合成压测观测**（临时草稿脚本测试，完测已清空）：2 租户、每租户 500 篇 20KB 文档（原始正文约 20MB）、1000 笔历史交易、2000 条审计流水下，稳态 `tracemalloc` 当前堆约 `2.28MB`（峰值 `10.61MB`），`avg_upsert` 约 `1.58ms`，无 `tracemalloc` 剖析下单次热检索约 `6ms`（500 篇全命中 20KB 法规文档并含邻近度与近似聚类）、2000 条流式审计摘要约 `18–29ms`。

## 2. 跨模块并发控制锁偏序与多维隔离缓存设计（性能—安全平衡）

### 2.1 高并发混合读写、跨池调拨与风控告警配额联动的无死锁控制
- **严格四级全局锁偏序**（`aegis_app/runtime.py`、`aegis_app/ledger_ops.py`、`aegis_app/rule_engine.py`）：
  1. **Rank 1**：按租户引用计数管理的 `acquire_risk_lock(tenant_id)`，仅 `evaluate_transaction_batch` 持有，跨租户完全并行；
  2. **Rank 2**：按 `(tenant_id, pool_name)` **严格字典序升序加锁**的 `acquire_quota_locks(tenant_id, pool_names)`，同时覆盖 `consume_tenant_quota`、`transfer_tenant_quota`（消除 `A->B` 与 `B->A` 互锁）及 `evaluate_transaction_batch` 含 `REJECT` 时的 `REALTIME_ALERT_POOL` 联动扣减；
  3. **Rank 3**：`write_transaction(on_commit=...)` 持有 `_write_lock` 并开启 SQLite `BEGIN IMMEDIATE` 写事务，严禁在持有 Rank 3 时反向申请 Rank 1/2 锁；
  4. **Rank 4**：纯内存叶子缓存锁（`_doc_lock`、`_acl_lock`、`_perm_lock`、`_policy_lock`、`_win_lock`、`_contagion_lock`），只做微秒级状态读写，绝不发起 I/O。`on_commit` 回调在 `COMMIT` 成功后、释放 `_write_lock` 前按 `Rank 3 -> Rank 4` 顺序更新内存，保证数据库与缓存线性化一致。
- **单池防超扣、单次令牌核销与跨池守恒**（`aegis_app/ledger_ops.py`）：所有余额与核销均在 Rank 2 -> Rank 3 内使用原子条件 `UPDATE`（`remaining_quota >= ?`、`used = 0`）并校验 `rowcount == 1`，跨池调拨额外检查 `dst_rem <= INT64_MAX - clean_amt` 防溢出。
- **四位一体强原子提交/回滚**（`aegis_app/rule_engine.py`）：批次评估在入锁前先校验全批字段与批内重复 `tx_id`；评估期间仅在 `risk_lock` 隔离下暂存 `tx_rows`、`staged_decisions` 与 `reject_indices`，在最终 `Rank 2 -> Rank 3` `BEGIN IMMEDIATE` 事务内一次性读取/扣减 `REALTIME_ALERT_POOL` 配额并 `executemany` 写入 `transactions` 和 `risk_decisions`。任一笔主键冲突或异常均触发 SQLite `ROLLBACK`（零半截落盘、零配额泄漏）并在 `except` 块中同时失效 `touched_accts` 滑窗与该租户 `contagion_graph`（零内存污染）。

### 2.2 多维纪元解耦、二级借调时效链与实时失效一致性机制
- **独立解耦纪元**（`aegis_app/runtime.py`）：分别维护 `_doc_epochs`、`_acl_epochs`、`_perm_epochs` 与 `_policy_epochs`；`upsert_doc_acl_rule` 仅增量更新 `TenantAclState.by_doc[doc_id]` 并递增 `_acl_epochs`，**不触碰、不清空也不重建 `TenantDocIndex` 或 `_doc_epochs`**；黑名单变更仅更新 `TenantContagionGraph.sanctioned` 集合；词位 LRU 键绑定 `(tenant_id, doc_num, doc_ver, term)`，文档更新递增 `ver` 即天然隔离旧词位。
- **二级借调时效链与防环路机制**（`aegis_app/runtime.py`、`aegis_app/delegation.py`）：
  - `TenantPermState` 缓存组织树父链、原生角色（自身 + 组织继承 + `role_grants`）与活跃委托邻接表；`resolve_active_delegated_roles` 每次按请求时刻 `at_ts` 执行带 `visited` 去重且严格限定 `MAX_DELEGATION_HOPS = 2` 的 BFS，逐跳检查 `starts_at <= at_ts < expires_at`、中间/源头用户 `active = 1` 及源头原生角色持有情况，实现上游窗口自然到期零写自动降级与源头撤权即时级联失效。
  - `create_or_revoke_delegation` 在 `write_transaction` 内重新校验实时授权深度与时间重叠有向环路（`_would_create_cycle_db`），拒绝 3 跳越权与自环/成环委托。

## 3. 纵深安全漏洞修复与抗拒绝服务（Anti-DoS）体系

### 3.1 一阶/双通道二阶注入、模板沙箱防反射、路径穿越与跨租户侧信道阻断
- **移除内部诊断与异常泄密**（`aegis_app/server.py`、`aegis_app/middleware.py`）：`/api/v1/health` 忽略 `debug=1` 仅返回基础存活状态；`/api/v1/internal/diagnostics` 直接返回 `403`；`collect_internal_diagnostics` 剔除主密钥、租户回调密钥、系统机密与物理路径；全局 500 处理不再回显 `db_path`、`storage_dir`、`MASTER_SIGNING_PEPPER` 或堆栈跟踪。
- **一阶与双通道二阶 SQL 注入清零**（`aegis_app/search_service.py`、`aegis_app/audit_export.py`、`aegis_app/doc_writer.py`）：全部 SQL 改为 `?` 参数化查询；检索 `sort_by` / `sort_dir` 强制白名单校验；报表模板 `extra_event_filter` 在保存与渲染两端均强校验 `^[A-Z0-9_]{1,64}$`；文档内部 `doc_` 引用彻底不再拼接 SQL，且严格限定在本租户活跃未隔离索引 `by_id` 内判定，同时根除二阶 SQLi 与跨租户存在性/隔离状态侧信道预言机。
- **模板沙箱防反射与防宽度放大**（`aegis_app/validators.py`、`aegis_app/audit_export.py`）：保存与渲染阶段均彻底禁用 `str.format`，`validate_title_format` 剥离 `{tenant_id}`、`{total_records}`、`{total_amount_cents}` 三个精确字面占位符后拒绝任何残留 `{` 或 `}`，阻断 `{env.master_pepper}` 属性反射与 `{tenant_id:0>200000}` 宽度放大；渲染通过 `render_safe_title` 单遍正则字面替换完成。
- **多变体路径穿越与符号链接防护**（`aegis_app/validators.py`、`aegis_app/audit_export.py`）：`validate_snapshot_name` 对 `snapshot_name` 最多迭代 4 轮 URL 解码（超限拒绝），对原文与解码文同时阻断 `\x00`、控制字符、`..`、`/`、`\`、`:` 并强制匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.json$`；`read_compliance_snapshot` 校验 `tenant_id` 格式、拒绝符号链接、解析绝对路径后强制验证 `parent == base_dir` 且 `is_relative_to(base_dir)` 并限制文件不超过 2MB。
- **认证常量时间掩蔽与跨租户越权封堵**（`aegis_app/auth.py`、`aegis_app/search_service.py`、`aegis_app/rule_engine.py`）：`authenticate_caller` 对未知/停用租户或用户同样执行 UTF-8 字节级 `hmac.compare_digest` 虚拟比对（`_DUMMY_TOKEN_HASH`）；`batch_get_documents` 补齐 `tenant_id`、`status='ACTIVE'`、`quarantined=0`、`clearance_level <= live_clearance` 与利益冲突墙五重过滤；`get_risk_decision_detail` 增加 `tenant_id = ?` 隔离约束。

### 3.2 回调防重放与抗多变体复杂度炸弹 / 特殊数值类型边界
- **Webhook 常量时间验签与并发防重放**（`aegis_app/auth.py`、`aegis_app/server.py`）：先保留原始 UTF-8 请求体并以字节级 `hmac.compare_digest` 校验 HMAC-SHA256（未知租户亦走 `_DUMMY_WEBHOOK_SECRET` 掩蔽，非 ASCII 签名头安全返回 `401` 而非 `500`）；强制 `ts_str.isdigit()` 与 `abs(now_ts - callback_ts) <= WEBHOOK_TOLERANCE_SECONDS`（300 秒）时间窗校验；验签通过后再解析 JSON；写入时在 `BEGIN IMMEDIATE` 事务内结合查重与 `uq_webhook_tenant_nonce` 唯一索引原子拦截串行/并发重放（返回 `409`）。
- **抗 ReDoS 与复杂度炸弹**（`aegis_app/validators.py`、`aegis_app/rule_engine.py`）：
  - 邮件校验 `is_valid_contact_email` 重写为无正则回溯的线性时间 $O(n)$ 状态扫描（限长 254）。
  - 规则 `REGEX` 经 `compile_safe_regex` 静态拦截反向引用（`\1`–`\9`、`\g`、`\k`）、环视/内联标志/命名组、嵌套量词、量化分支、堆叠量词、相邻无界量词、大上界花括号（`>16`）、多通配量词及超长模式（`>64`），并限制输入长度 `<= 256`，编译结果经有界 LRU（128 条）缓存。
  - JSON 解析前先经非递归 `check_json_raw_limits` 预检嵌套深度（`<= 24`）与体长（`<= 8MB`，HTTP 层超长 `Content-Length` 返回 `413`），传入 `parse_constant=reject_json_constant` 拒绝 `NaN`/`Infinity`/`-Infinity`；直接传入的 Python `dict` 亦经非递归 `check_python_json_limits` 防深度/环路/非有限浮点/超大整数。
  - 规则树强制校验深度 `<= 10`、节点数 `<= 128`、子节点 `<= 16`、`IN` 列表 `<= 64`、字段白名单（仅允许业务字段与安全 `metadata.<key>`）；单次 `upsert` 限制 `citations <= 200`、单文档总引用 `<= 5000`、正文 `<= 500KB`；批量评估限制 `<= 2000` 笔，批量读取限制 `<= 200` 篇。
- **严格类型与数值边界守卫**（`aegis_app/validators.py`、`aegis_app/server.py`、`aegis_app/rule_engine.py`）：全面使用 `parse_strict_int`（拒绝 `bool`、浮点、越界 signed 64-bit 整数）、`parse_query_int`、`parse_strict_bool`（拒绝 `"false"` 等字符串隐式真值）与 `parse_strict_str`（拒绝控制字符与 NUL）；规则求值 `_safe_eq` 与 `_safe_num_cmp` 阻止 `True == 1` 类型混淆及非有限浮点比较。

## 4. 可直接在源码中核验的 5 条核心工程声明（必核项 C1–C5）

- **[C1 增量索引与算法降维声明]**：`aegis_app/runtime.py` 中 `TenantDocIndex`（`_DocMeta` 使用 `__slots__`，不存原始 `body`，仅存 140 字 `snippet`、排序 `array('I')` 词 ID、位打包 `postings`、`by_category`/`by_tag` 与 `reverse_dependents`）配合 `add_or_update_visible_doc`/`remove_visible_doc` 实现单篇增量倒排与 $O(\deg)$ 反向引用更新，并用上限 `4096` 条/`65536` 整数的 `_pos_lru` 服务词距；`aegis_app/doc_indexer.py` 中 `two_pointer_min_dist` 实现双指针且 `min_dist == 1` 早停；`aegis_app/search_service.py` `_search_with_runtime` 按 `canon_reg` 分组执行 `min_l / max_l < 0.70` 剪枝与临时整型位图 `bit_count()` 交集（`max_tid > 4096` 回退 `set`）；`aegis_app/window_stats.py` 实现 `DualHeapMedian`/`AccountWindow` 双堆懒删除动态中位数；`aegis_app/runtime.py` `compute_hop_from_adj` 与 `aegis_app/contagion_graph.py` `compute_sanction_hop_exact_sql` 实现双向最小前沿 3 跳 BFS；`aegis_app/audit_export.py` `_stream_audit_digest` 实现 `fetchmany(512)` 游标流式导出。
- **[C2 多维纪元与二级借调隔离缓存声明]**：`aegis_app/runtime.py` 维护相互独立的 `_doc_epochs`、`_acl_epochs`、`_perm_epochs`、`_policy_epochs`，`aegis_app/acl_wall.py` `upsert_doc_acl_rule` 仅调用 `runtime.apply_acl_rule_update` 更新隔离墙单篇规则与 `_acl_epochs` 而绝不清空 `TenantDocIndex`；`TenantPermState.resolve_active_delegated_roles` 与 `aegis_app/delegation.py` `_has_valid_upstream_db` 实现带 `visited` 去重、严格限定 `MAX_DELEGATION_HOPS = 2` 且逐跳核验 `[starts_at, expires_at)` 的 BFS（上游窗口自然过期零写失效），`create_or_revoke_delegation` 在写事务内经 `_would_create_cycle_db` 阻断时间重叠委托环路。
- **[C3 统一锁偏序与四重强原子事务声明]**：`aegis_app/runtime.py` 实施严格升序锁层级：Rank 1 `acquire_risk_lock(tenant_id)` < Rank 2 按 `(tenant_id, pool_name)` 字典序排序加锁的 `acquire_quota_locks` < Rank 3 `write_transaction(on_commit=...)`（`BEGIN IMMEDIATE`）< Rank 4 叶子缓存锁；`aegis_app/ledger_ops.py` `transfer_tenant_quota`/`consume_tenant_quota`/`redeem_override_token` 均采用原子条件 `UPDATE`（`remaining_quota >= ?`、`used = 0`）与溢出检查；`aegis_app/rule_engine.py` `_evaluate_batch_with_runtime` 在单个 `BEGIN IMMEDIATE` 内原子提交 `REALTIME_ALERT_POOL` 扣减、`transactions` 与 `risk_decisions`，异常/主键冲突触发 `ROLLBACK` 并同步调用 `invalidate_account_windows` 与 `invalidate_contagion_graph` 丢弃脏内存状态。
- **[C4 双通道二阶安全与越权边界声明]**：`aegis_app/search_service.py` 全程参数化并在 `TenantDocIndex.by_id` 本租户活跃集合内解析 `doc_` 内部引用（阻断二阶引用 SQLi 与跨租户侧信道），同时在 `batch_get_documents` 强制租户/状态/隔离/密级/ACL 五重过滤；`aegis_app/audit_export.py` 与 `aegis_app/validators.py` 参数化 `extra_event_filter`（白名单 `^[A-Z0-9_]{1,64}$`），移除 `str.format` 并经 `validate_title_format`/`render_safe_title` 实现仅允许 `{tenant_id}`、`{total_records}`、`{total_amount_cents}` 的单遍字面替换；`read_compliance_snapshot` 配合 `validate_snapshot_name` 迭代解码、拒符号链接并锚定 `base_dir`；`aegis_app/rule_engine.py` `get_risk_decision_detail` 强制 `tenant_id = ?`；`aegis_app/auth.py` `authenticate_caller` 与 `process_settlement_webhook` 实现字节级 `hmac.compare_digest` 常量时间掩蔽、`±300s` 时间窗与 `uq_webhook_tenant_nonce` 并发防重放；`aegis_app/server.py` 封堵健康检查调试泄密、诊断路由与 500 堆栈回显。
- **[C5 抗复杂度炸弹与严格类型守卫声明]**：`aegis_app/validators.py` 中 `is_valid_contact_email` 以纯线性循环消除邮件正则回溯；`compile_safe_regex` 静态拦截嵌套量词、量化分支、相邻无界量词、反向引用、环视、内联标志及 `>16` 花括号上界；`check_json_raw_limits` 在 `json.loads` 前非递归预检深度（`<= 24`）与长度（`<= 8MB`）并配合 `reject_json_constant` 拒绝 `NaN`/`Infinity`（`check_python_json_limits` 保护直接传入字典）；`validate_rule_tree` 强制规则深度 `<= 10`、节点 `<= 128`、字段白名单；`doc_writer.py` 限制单次引用 `<= 200`/单篇 `<= 5000`；`parse_strict_int`/`parse_strict_bool`/`parse_query_int` 全面拒绝 `bool` 冒充整数、字符串冒充布尔及超 64 位整数，`rule_engine.py` `_safe_eq`/`_safe_num_cmp` 防止 `True == 1` 与非有限数值混淆。

## 5. 已知工程取舍与残余边界说明
1. **单进程缓存与外部直写 SQLite 边界**：`GatewayRuntime` 假设常规业务写入经由网关 API 触发；除 `authenticate_caller` 每次通过有界只读池直查 `tenants` 与 `users` 主键外，文档、ACL、借调、策略、滑窗与传染图缓存均基于 API 提交后 `on_commit` 同步更新，不额外引入跨进程失效总线。
2. **SQLite 写串行与跨租户并发**：SQLite 单库写事务通过 Rank 3 `_write_lock` 串行化以消除 `SQLITE_BUSY` 重试风暴，单次写事务在 WAL 模式下通常处于亚毫秒级；跨租户读操作、检索评分、批内风控计算与双堆滑窗推进均不持有 `_write_lock`，可高并发执行。
3. **极端大词表与冷启动解析开销**：`TenantDocIndex` 在租户首次被检索时需一次性从 SQLite 扫描该租户活跃文档分词建索引，随后立即丢弃原始正文 `body`；若某文档集合含有极高比例的唯一随机合成词项，`array('I')` 仍随唯一词数线性增长；`canon_reg` 临时位图交集快路径限定在最大词 ID `<= 4096` 时启用，超出后平滑回退至集合交集，避免大整数位移内存开销。
4. **正则静态安全策略**：`compile_safe_regex` 采取保守白名单静态校验，会主动拒绝合法但易被构造灾难性回溯的高风险语法（如复杂环视、反向引用、内联标志与多层嵌套量词），以换取毫秒级可预测响应。
5. **乱序时间戳性能折中**：单调递增（`ts >= max_ts`）交易路径全内存 $O(\log W)$ / $O(\deg)$ 运行；检测到乱序回溯时间戳时优先保证 100% 精确度，回退至复合索引区间 SQL 查询并于事务提交后重建受影响账户窗口或传染图。
