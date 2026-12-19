# 性能剖析与安全加固阐述（EXPLANATION.md）

## 1. 核心性能瓶颈诊断与增量算法/存储降维方案

### 1.1 存储层、连接管理与查询放大（I/O 层）治理
- **连接池与 SQLite 参数调优（`aegis_app/db.py`）**：原版每次请求与内部循环均重复调用 `sqlite3.connect()` / `close()`，且未启用 WAL 与复合索引。重构后在 `db.py` 中启用 `PRAGMA journal_mode=WAL`、`synchronous=NORMAL`、`busy_timeout=30000`、`temp_store=MEMORY`、`cache_size=-16384`，并提供有界线程安全连接池 `borrow_connection()`（`isolation_level=None` 自动提交模式，支持写路径显式 `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` 与异常自动回滚，每库上限 12 条连接）。
- **复合索引覆盖（`aegis_app/db.py`）**：在 `INDEXES_SQL` 中为 `org_nodes`、`users`、`role_grants`、`delegation_grants`、`doc_acl_rules`、`compliance_docs`、`doc_citations`、`transactions`、`risk_decisions`、`audit_logs` 补齐多租户复合索引，并为 `webhook_events(tenant_id, nonce)` 添加唯一索引（兼容存量脏数据的降级索引创建）。
- **消除循环内 N+1 查询**：
  - `aegis_app/search_service.py`：移除 `for row in raw_rows` 循环内反复调用 `resolve_effective_permissions()` 与 `_get_doc_citation_count()` 的问题，改为单次认证后解析有效密级，直接从租户内存索引读取预计算 `valid_citation_count`。
  - `aegis_app/acl_wall.py` 与 `aegis_app/delegation.py`：移除 `while` 循环逐跳新开数据库连接的做法，按独立纪元一次性加载并缓存租户组织结构、原生角色与委托原始区间边。
  - `aegis_app/rule_engine.py`：批次评估合并为单个 `BEGIN IMMEDIATE` 事务，使用 `executemany` 批量落盘 `transactions` 与 `risk_decisions`，消除逐笔建连与逐笔提交。

### 1.2 核心算法时间复杂度、增量索引与常驻堆内存控制
- **紧凑单篇增量倒排索引与反向引用传播（`aegis_app/doc_indexer.py`、`aegis_app/doc_writer.py`、`aegis_app/search_service.py`）**：
  - 使用 `__slots__` 定义 `CompactDocEntry`，以租户级整数词表（`term_to_id`）保存封顶词频 `title_tf`（上限 5）、`body_tf`（上限 12）、有序词下标 `body_positions` 与 `token_set: frozenset[int]`；**仅保留 140 字符 `snippet`，绝不将完整原始 `body` 正文常驻内存**。
  - 维护 `TenantDocIndex.postings` 倒排索引与 `reverse_dependents` 反向引用图。`upsert` / `retire` / `quarantine` 仅对单篇文档增量更新（复杂度 $O(|tokens| + \deg)$），并沿 `reverse_dependents[doc_id]` 局部传播 `valid_citation_count` 增量，杜绝整表重查与整租户倒排重建。
- **双指针短语词距与早停（`aegis_app/doc_indexer.py`）**：`compute_proximity_from_positions()` 将原版 $O(|pos_a| \cdot |pos_b|)$ 双重循环降维为有序下标双指针 $O(|pos_a| + |pos_b|)$，并在命中 `min_dist == 1` 时立即早停返回。
- **按法规编号分桶 + 大小比值剪枝去重（`aegis_app/search_service.py`、`aegis_app/doc_indexer.py`）**：`search_documents()` 按归一化法规号 `canon_reg` 分桶执行贪心簇折叠，保持与原版相同的代表选择顺序；`jaccard_similarity_from_sets()` 在计算集合交集前执行 `min_l / max_l < 0.70` 剪枝，时间复杂度从全候选 $O(K^2 \cdot L)$ 降至桶内剪枝后的 $O(\min(|A|, |B|))$。
- **双堆惰性删除动态中位数 + 乱序精确回退（`aegis_app/window_stats.py`、`aegis_app/rule_engine.py`）**：`SlidingMedianTracker` 以大顶堆/小顶堆加 `Counter` 惰性删除维护单调滑窗中位数（插入/删除均摊 $O(\log W)$，查询 $O(1)$），替代原版 $O(W^2)$ 冒泡排序。遇到乱序时间戳（`ts < max_ts`）时精确回退至 `(tenant_id, account_id, ts)` 索引区间查询并合并本批先序交易，使用内置 Timsort `sorted()` 计算精确中位数。
- **双向 2 跳反向 BFS 制裁传染图（`aegis_app/contagion_graph.py`）**：`TenantContagionGraph` 按租户增量维护无向边 `(u, v) -> list[int ts]` 与随 `sanction_epoch` 刷新的受制裁实体集合；`compute_sanction_contagion_hop()` 从交易两端 `{account_id, counterparty_id}` 出发执行 `collections.deque` 最多 2 跳 BFS，直接命中返回 1、一跳邻居命中返回 2、二跳命中返回 3，避免每笔交易全表扫描与 `list.pop(0)`。
- **流式审计摘要导出（`aegis_app/audit_export.py`）**：`_stream_audit_digest()` 仅查询所需的 6 个字段（不读取 `payload_json`），以 `fetchmany(500)` 分批流式计算 `rolling_sha256` 与分布统计，彻底移除 `fetchall()` 与双重 `copy.deepcopy()`，将常驻内存压降至 $O(1)$（仅 500 行缓冲与最多 50 条样本）。
- **零失真保障**：完整保留打分权重、标题/正文词频封顶（5/12）、邻近度公式（`2.4 / d`, `1 <= d <= 6`）、主权央行豁免规则 `apply_sovereign_settlement_adjustment`、法规别名归一化 `canonicalize_regulation_code` 及 `rolling_sha256` 行格式。

## 2. 跨模块并发控制锁偏序与多维隔离缓存设计（性能—安全平衡）

### 2.1 高并发混合读写、跨池调拨与风控告警配额联动的无死锁控制
- **跨租户无全局大锁**：`aegis_app/state.py` 中的 `TenantState` 按租户隔离锁与缓存，读路径（检索、审计导出、决策查询）完全不获取写锁，跨租户可充分并发。
- **统一配额/调拨无死锁偏序（`aegis_app/ledger_ops.py`、`aegis_app/rule_engine.py`）**：
  - 所有配额扣减（`consume_tenant_quota`）、跨池调拨（`transfer_tenant_quota`）、告警配额扣减（`try_consume_realtime_alert_quota_conn`）与应急令牌核销（`redeem_override_token`）均通过单个 SQLite `BEGIN IMMEDIATE` 事务内原子条件 `UPDATE ... WHERE remaining_quota >= ?`（或 `used = 0`）执行，**绝不在持有 SQLite 写事务锁期间再去申请 Python 锁**。
  - `transfer_tenant_quota()` 对源/目标池名称按字典序固定排序查询后再执行原子扣减与入账，配合单层 `BEGIN IMMEDIATE` 序列化，与高并发双向交叉调拨及 `evaluate-batch` 联动扣减 `REALTIME_ALERT_POOL` 之间彻底零死锁、总额严格守恒、余额非负。
- **四位一体强原子回滚（`aegis_app/rule_engine.py`）**：`evaluate_transaction_batch()` 在租户级 `risk_lock` 内以单连接 `BEGIN IMMEDIATE` 事务同时覆盖策略读取、告警配额扣减、`transactions` 与 `risk_decisions` 写入；期间滑窗状态操作在克隆的 `working_wins` 上进行，传染图新边暂存于 `staged_edges`。仅当 `COMMIT` 成功后才切换 `shared_wins` 并调用 `commit_graph_edges()`；任一交易校验失败或主键冲突触发 `ROLLBACK`，实现数据库、滑窗、传染图与 `REALTIME_ALERT_POOL` 四重零半截落盘、零配额泄漏、零内存污染。

### 2.2 多维纪元解耦、二级借调时效链与实时失效一致性机制
- **五维纪元彻底解耦（`aegis_app/state.py`）**：每租户独立维护 `doc_epoch`、`acl_epoch`、`auth_epoch`、`policy_epoch`、`sanction_epoch`。修改 `doc-acl`（`acl_wall.py`）仅递增 `acl_epoch`，绝对不触碰或清空 `doc_index` / `doc_epoch`；更新黑名单仅递增 `sanction_epoch`；更新策略仅递增 `policy_epoch`；撤权/变更委托仅递增 `auth_epoch`。
- **2 跳借调实时零写降级与防环路（`aegis_app/delegation.py`）**：`_TenantAuthSnapshot` 仅缓存原生角色与委托原始 `[starts_at, expires_at)` 边，**不缓存最终“当前有效”的布尔结果**。每次鉴权由 `_has_valid_upstream_role()` 基于 `at_ts` 实时执行带 `visited` 防环集合与 `max_hops=2` 深度剪枝的 BFS，确保：
  1. 上游一级借调自然到期时下游二级借调无需任何写操作即可自动降级；
  2. 源头撤权或禁用用户立即触发下游级联失效；
  3. 有向环路（如 `A -> B -> A`）安全终止，绝无 `RecursionError`。
- **三级利益冲突隔离墙缓存（`aegis_app/acl_wall.py`）**：`is_doc_blocked_by_wall()` 严格遵循 `USER ALLOW > USER DENY > 最近 ORG_NODE（同节点 DENY 优先）> 默认放行`。

## 3. 纵深安全漏洞修复与抗拒绝服务（Anti-DoS）体系

### 3.1 一阶/双通道二阶注入、模板沙箱防反射、路径穿越与跨租户侧信道阻断
- **彻底消除一阶与二阶 SQL 注入**：
  - `aegis_app/search_service.py`：移除 `search_documents()` 中的 SQL 字符串拼接，`sort_by` / `sort_dir` 严格白名单校验；完全移除原版 `_get_doc_citation_count()` 中按 `cited_by_ref` 拼接查询的二阶 SQL 注入与跨租户查询逻辑。
  - `aegis_app/audit_export.py`：`export_audit_digest()` 与 `render_saved_report()` 全部改用 `?` 参数化占位符，并在保存与渲染两处校验 `extra_event_filter` 匹配 `^[A-Z0-9_]{1,64}$`。
- **报表模板零 `str.format` 沙箱渲染（`aegis_app/audit_export.py`）**：完全移除 `str.format(..., env=RUNTIME_ENV)`，`_validate_title_format()` 严格检查成对花括号与字面键白名单 `{tenant_id, total_records, total_amount_cents}`，`_render_title_safe()` 使用纯正则单遍字面替换，彻底阻断属性反射泄密与 `:0>200000` 宽度放大。
- **跨租户隔离与防侧信道**：
  - `aegis_app/doc_indexer.py`：内部 `doc_` 引用仅在当前租户 `TenantDocIndex.docs` 内校验 `ACTIVE` 且未隔离，根除跨租户 `doc_` 引用存在性/状态侧信道。
  - `aegis_app/search_service.py`：`batch_get_documents()` 补齐 `tenant_id`、`status='ACTIVE'`、`quarantined=0`、密级与利益冲突墙校验，并限制单批最多 200 条。
  - `aegis_app/rule_engine.py`：`get_risk_decision_detail()` 补齐 `AND tenant_id = ?`，修复跨租户 IDOR。
  - `aegis_app/auth.py`：API Token 校验与 Webhook 验签全部改用 `hmac.compare_digest`，并对未知/禁用租户或用户执行 `_DUMMY_TOKEN_HASH` 虚拟常量时间比较。
- **路径穿越与诊断泄密阻断**：
  - `aegis_app/audit_export.py`：`read_compliance_snapshot()` 执行有界递归 URL 解码，拒绝 `%`、`\x00`、`/`、`\`、`..` 及非法字符，拒绝符号链接，并使用 `resolve()` + `is_relative_to(base_dir)` 双重锚定租户 `snapshots/` 目录。
  - `aegis_app/server.py` 与 `aegis_app/middleware.py`：移除 `/api/v1/health?debug=1` 诊断输出、移除 `/api/v1/internal/diagnostics` 暴露，移除 500 响应中的 `debug_context`（物理路径、主密钥与堆栈）。

### 3.2 回调防重放与抗多变体复杂度炸弹 / 特殊数值类型边界
- **Webhook 纵深防护（`aegis_app/auth.py`）**：强制校验 `abs(now_ts - callback_ts) <= 300` 时间窗、`hmac.compare_digest` 常量时间验签，并借助 `BEGIN IMMEDIATE` + `webhook_events(tenant_id, nonce)` 唯一索引阻断串行/并发 Nonce 重放（返回 409）。
- **抗 ReDoS 与正则炸弹（`aegis_app/validation.py`、`aegis_app/rule_engine.py`）**：
  - `validate_contact_email_linear()` 以纯线性 $O(n)$ 字符校验替代指数回溯邮箱正则。
  - `validate_safe_regex()` 拒绝超长模式（`> 128`）、反向引用、环视、嵌套量词、连续量词与大花括号上界（`> 64`），并限制待匹配文本长度 `<= 1024`。
- **JSON 预检、规则树与引用预算（`aegis_app/validation.py`、`aegis_app/middleware.py`、`aegis_app/doc_writer.py`、`aegis_app/server.py`）**：
  - `parse_json_payload()` 先限制字节上限（4 MB），再在 `json.loads()` 前调用 `check_json_depth()` 预检嵌套深度（`<= 32`），并传入 `parse_constant=reject_json_constant` 拒绝 `NaN`/`Infinity`。
  - `_validate_rule_tree()` 限制规则树深度 `<= 16`、总节点数 `<= 128`、子节点数 `<= 64`、`IN` 列表 `<= 128`。
  - `upsert_compliance_document()` 限制单篇引用数 `<= 500`、单条引用长度 `<= 128`。
  - HTTP `GatewayHTTPHandler._dispatch()` 校验 `Content-Length` 非负且 `<= 4 MB`。
- **严格数值与类型守卫（`aegis_app/validation.py`）**：`parse_strict_int()` 与 `parse_strict_number()` 明确拒绝 `bool`、`NaN`、`Infinity` 及超出 64 位有符号整数范围的数值；`EQ` 比较禁止 `bool` 与数字混等。

## 4. 可直接在源码中核验的 5 条核心工程声明（必核项 C1–C5）

- **[C1 增量索引与算法降维声明]**：`aegis_app/doc_indexer.py` 中 `CompactDocEntry`（`__slots__`，仅存 140 字符 `snippet` 与整数词 ID 统计，不常驻原始 `body`）与 `TenantDocIndex`（维护 `postings` 与 `reverse_dependents`）配合 `notify_doc_upserted` / `notify_doc_state_changed` 实现单篇增量索引与 $O(\deg)$ 反向引用局部传播；`compute_proximity_from_positions` 实现双指针词距与 `min_dist == 1` 早停；`jaccard_similarity_from_sets` 实现 `min_l / max_l < 0.70` 剪枝；`aegis_app/window_stats.py` 中 `SlidingMedianTracker` 实现双堆惰性删除 $O(\log W)$ 滑窗中位数（乱序回退 `_query_window_exact_fallback`）；`aegis_app/contagion_graph.py` 中 `compute_sanction_contagion_hop` 实现反向 2 跳 BFS；`aegis_app/audit_export.py` 中 `_stream_audit_digest` 实现 `fetchmany(500)` 流式摘要。
- **[C2 多维纪元与二级借调隔离缓存声明]**：`aegis_app/state.py` 中 `TenantState` 解耦维护 `doc_epoch`、`acl_epoch`、`auth_epoch`、`policy_epoch`、`sanction_epoch` 五维纪元；`aegis_app/acl_wall.py` 中 `upsert_doc_acl_rule` 仅递增 `acl_epoch` 不触碰 `doc_index` / `doc_epoch`；`aegis_app/delegation.py` 中 `_TenantAuthSnapshot` 仅缓存委托原始区间边，`_has_valid_upstream_role` 每次按 `at_ts` 执行带 `visited` 防环与 `max_hops=2` 剪枝的实时 BFS，保障上游过期零写降级与源头撤权级联失效。
- **[C3 统一锁偏序与四重强原子事务声明]**：`aegis_app/ledger_ops.py` 中 `transfer_tenant_quota`（按字典序读取两池）、`consume_tenant_quota`、`redeem_override_token` 与 `try_consume_realtime_alert_quota_conn` 全部通过单层 SQLite `BEGIN IMMEDIATE` 原子条件更新实现，绝不在 SQLite 写事务内申请 Python 锁；`aegis_app/rule_engine.py` 中 `evaluate_transaction_batch` 在 `tenant_state.risk_lock` 下以单连接 `BEGIN IMMEDIATE` 事务包裹策略读取、告警扣减与交易/决策落盘，滑窗使用 `working_wins` 副本、新边暂存于 `staged_edges`，仅 `COMMIT` 成功后才提交内存状态，实现四重强原子回滚。
- **[C4 双通道二阶安全与越权边界声明]**：`aegis_app/search_service.py` 彻底参数化查询并白名单校验 `sort_by`/`sort_dir`，`batch_get_documents` 补齐租户/状态/隔离/密级/ACL 全校验；`aegis_app/doc_indexer.py` 仅在当前租户内存索引内判定 `doc_` 内部引用有效性；`aegis_app/audit_export.py` 中 `render_saved_report` 对 `extra_event_filter` 执行正则白名单与参数化查询，`_validate_title_format` + `_render_title_safe` 移除 `str.format` 改用纯字面占位符替换，`read_compliance_snapshot` 执行递归 URL 解码、禁符号链接与 `resolve().is_relative_to()` 锚定；`aegis_app/rule_engine.py` 中 `get_risk_decision_detail` 补齐 `tenant_id` 约束；`aegis_app/auth.py` 补齐 `hmac.compare_digest`、`_DUMMY_TOKEN_HASH` 掩蔽、±300s 时间窗与唯一索引防重放。
- **[C5 抗复杂度炸弹与严格类型守卫声明]**：`aegis_app/validation.py` 提供 `validate_contact_email_linear`（线性邮箱校验）、`validate_safe_regex`（阻断反向引用/环视/嵌套量词/连续量词/上界 `> 64`）、`check_json_depth`（`json.loads` 前深度 `<= 32` 预检）、`reject_json_constant`（拒绝 `NaN`/`Infinity`）与 `parse_strict_int` / `parse_strict_number`（拒绝 `bool` 与越界整数）；`aegis_app/rule_engine.py` 中 `_validate_rule_tree` 与 `eval_rule_node` 强制执行深度 `<= 16`、节点 `<= 128`、子节点 `<= 64` 预算；`aegis_app/doc_writer.py` 强制限制单篇引用数 `<= 500` 与单条长度 `<= 128`。

## 5. 已知工程取舍与残余边界说明
1. **单进程内存索引与多进程部署边界**：`TenantDocIndex`、`TenantContagionGraph` 与 `AccountWindowState` 驻留于单进程 `aegis_app/state.py` 中，适合本题单网关实例多并发线程架构；若未来扩展为多进程集群，需引入跨进程版本号广播或外置缓存失效总线。
2. **SQLite 写事务串行上限**：依托 WAL 模式、有界连接池与 `BEGIN IMMEDIATE` 可实现无死锁与强原子一致，但极端高并发同库写入仍受 SQLite 单写者锁吞吐天花板约束；读请求与跨租户内存计算不受写锁阻塞。
3. **乱序交易回退与内存预算权衡**：正常单调时间戳走 $O(\log W)$ 双堆滑窗；极少数乱序时间戳为确保 100% 精确无失真而回退至带索引的 SQLite 区间查询，并清空受影响账户的共享滑窗缓存以待下次按需重建。
4. **正则安全校验保守策略**：`validate_safe_regex()` 采用白名单/静态特征拦截以杜绝回溯炸弹，对极少数无害但含嵌套分组量词的复杂正则会采取保守拒绝（返回 400）。
