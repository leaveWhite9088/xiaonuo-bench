# 性能剖析与安全加固阐述（EXPLANATION.md）

## 1. 核心性能瓶颈诊断与增量算法/存储降维方案

### 1.1 存储层、连接管理与查询放大（I/O 层）治理
- **连接风暴与隐式事务升级死锁**：原系统在鉴权、组织谱系逐级上溯、委托递归查询、逐文档权限校验、逐文档引用查询及逐笔交易落盘中反复开关 SQLite 连接，且默认 `isolation_level=""` 在高并发下易触发读升级写 `database is locked`。
  - **重构方案**：在 `aegis_app/db.py` 实现有界 LIFO 连接池 `SQLiteConnectionPool`（上限 `SQLITE_POOL_MAX_SIZE=16`，`isolation_level=None` 显式管理 `BEGIN IMMEDIATE`/`COMMIT`/`ROLLBACK`），并通过 `_configure_connection` 统一开启 `WAL`、`synchronous=NORMAL`、`busy_timeout=30000`、`temp_store=MEMORY`、`cache_size=-2000`（限制每连接页缓存为 2 MB 以守住内存预算）。在 `aegis_app/state.py` 由 `EngineContext` 与 `weakref.finalize` 绑定网关生命周期，确保网关关闭/回收时释放全部连接句柄。
- **缺失复合索引与审计大表全表扫描**：原库除主键外无任何辅助索引，且 `audit_export.py` 读取超大 `payload_json` 并做全量 `fetchall()` + 双重 `copy.deepcopy`。
  - **重构方案**：在 `aegis_app/db.py` 的 `RUNTIME_INDEX_STATEMENTS` 与 `WEBHOOK_UNIQUE_INDEX_SQL` 幂等建立 11 个精准索引（含 `idx_transactions_tenant_acct_ts`、`idx_doc_acl_tenant_doc`、`idx_compliance_docs_tenant`、`idx_doc_citations_tenant_doc`、`idx_risk_decisions_tenant_dec`、覆盖索引 `idx_audit_logs_cover(tenant_id, log_id, ts, severity, event_type, amount_cents, masked_account)` 及防重放唯一索引 `idx_webhook_events_tenant_nonce(tenant_id, nonce)`）。
- **逐笔交易事务与跨模块 N+1 查询**：`evaluate_transaction_batch` 原先逐笔开启事务、逐笔重查策略、逐笔全表扫描 `transactions` 并无谓 `json.loads(metadata_json)`；`search_documents` 在候选文档循环内逐篇重算 `resolve_effective_permissions`、`is_doc_blocked_by_acl` 与 `_get_doc_citation_count`。
  - **重构方案**：改为每批单次 `BEGIN IMMEDIATE` 原子提交 + 租户级常驻增量状态索引；文档检索前单次解析调用者实时密级与组织谱系链，检索热路径零数据库 I/O。

### 1.2 核心算法时间复杂度、增量索引与常驻堆内存控制
- **紧凑单篇增量倒排索引与常驻堆内存压缩（`aegis_app/doc_indexer.py`）**：
  - 索引构建时通过 `fetchmany(256)` 流式分词后立即丢弃大体积原始正文 `body`，`DocIndexEntry` 采用 `__slots__` 仅保留 `snippet = body[:140]` 与按词表规模自适应的 `array('H'/'I')` 紧凑整数词集（2~4 字节/词）。
  - 倒排链 `CompactPostingList` 使用双 `array('I')`（`doc_nums` 与 32 位位压缩 `vals`：`bit 0..3` 为封顶 `body_tf`，`bit 4..6` 为封顶 `title_tf`，`bit 7` 为多次出现标志，`bit 8..31` 为单次出现位置），每条倒排仅占 8 字节，仅对同词出现 ≥2 次的少量项惰性分配 `multi_pos: dict[int, array('I')]`。
  - `upsert` / `retire` / `quarantine` 均通过 `apply_upsert` / `apply_retire` / `apply_quarantine` 执行**单篇增量更新**（时间复杂度 $O(|doc| + \text{deg}(doc))$），绝不重查整表或重建整租户倒排索引。
- **双向引用图增量传播（`aegis_app/doc_indexer.py`）**：
  - 维护 `doc_live_state`、`doc_all_refs`、`doc_cite_counts` 与内存反向依赖图 `reverse_dependents[source_doc_id] -> set[target_doc_id]`。当任一内部 `doc_` 源文档因 `upsert` / `retire` / `quarantine` 翻转活跃态时，`_set_live_state_and_propagate` 仅遍历 `reverse_dependents[doc_id]` 在 $O(\text{deg})$ 内精确增减被引用方的 `citation_count`；`doc_` 引用严格限定同一租户内存索引内判定。
- **短语词距邻近度降维（`aegis_app/doc_indexer.py`、`aegis_app/search_service.py`）**：
  - 由原版 $O(|D| \cdot |pos_a| \cdot |pos_b|)$ 降为单次出现内联 $O(1)$ 位移差计算、单/多混合 $O(\log k)$ 二分查找、多/多 $O(|pos_a| + |pos_b|)$ 双指针线性扫描，并在命中 `min_dist == 1` 时立即早停。
- **双轨法规近似修订簇折叠降维（`aegis_app/search_service.py`、`aegis_app/doc_indexer.py`）**：
  - 原版对所有候选对（含不同法规号）逐对重复分词并做 $O(T^2)$ 列表去重，整体 $O(M^2 \cdot T^2)$。现先按归一化法规号 `canon_reg` 分桶（不同法规号零比较），桶内先执行数学上界**集合大小比值剪枝**（`min_l / max_l < 0.70` 立即跳过），仅对通过剪枝的候选按需构造请求内临时 `set` 执行 C 级哈希交集（`jaccard_meets_threshold`），完整保留 `(-score, -updated_at, doc_id)` 聚类前序与最终稳定排序，输出 100% 零失真。
- **滑动窗口四维统计与精确动态中位数（`aegis_app/window_stats.py`）**：
  - 原版逐笔全表扫描 + $O(W^2)$ 冒泡排序。现实现 `LazyMedianHeap`（`__slots__` 双堆惰性删除 + 周期墓碑压缩，`add`/`remove` 均摊 $O(\log W)$，`median` $O(1)$）与 `AccountSlidingWindow`：单调递增时间流走 $O(\log W)$ 滑窗快路径；遇到乱序时间戳（`ts < max_seen_ts`）自动回退至基于 `idx_transactions_tenant_acct_ts` 的事务内精确区间查询（Timsort $O(k \log k)$）并在落入当前活跃窗时有序补插，保证任意顺序输入均 100% 精确。
- **三跳制裁传染动态图追踪（`aegis_app/contagion_graph.py`）**：
  - 原版逐笔全表建图 + 多源 `list.pop(0)` BFS，复杂度 $O(B \cdot (N + |S| \cdot (V + E)))$。现以 `TenantContagionIndex` 维护租户级升序时间戳邻接表，单边活跃检查 `_has_active_edge` 顺序流 $O(1)$、乱序 $O(\log k)$；`compute_hop` 采用**双向折半 1-Hop 交汇算法**（先取 `{account_id, counterparty_id}` 的 1 跳活跃邻居判定 hop=2，再按 `{n1_end}` 与 `sanctioned` 两侧总度数较小者展开 1 跳交汇判定 hop=3），彻底避免逐笔扫库与深层 BFS。
- **流式审计摘要导出（`aegis_app/audit_export.py`）**：
  - `_stream_audit_digest` 基于覆盖索引 `idx_audit_logs_cover` 仅查询 6 个摘要列（不触碰 `payload_json`），以 `cursor.fetchmany(1024)` 分批流式更新 `hashlib.sha256`、统计分布与 `samples`（上限 50），空间复杂度由 $O(N \cdot |payload|)$ 降至严格 $O(1)$。

## 2. 跨模块并发控制锁偏序与多维隔离缓存设计（性能—安全平衡）

### 2.1 高并发混合读写、跨池调拨与风控告警配额联动的无死锁控制
- **跨租户零全局大锁**：全部业务锁、读写锁与索引状态均挂载于 `EngineContext` 内的租户级 `TenantState`（`aegis_app/state.py`），不同租户并发读写互不阻塞；同一租户的文档检索、ACL 校验与鉴权采用写者优先 `RWLock`（多读并行，写操作微秒级完成且无写者饥饿）。
- **全局严格三层锁偏序（DAG，数学上消除 AB-BA 死锁与跨层死锁）**：
  - **Level 1（租户域锁）**：`auth_rwlock` / `acl_rwlock` / `doc_rwlock` / `risk_lock` / `webhook_lock`；
  - **Level 2（配额池与令牌锁）**：`TenantState.acquire_quota_locks(*quota_types)` 强制按配额池名称**字典序 `sorted(set(...))`** 依次加锁（例如 `REALTIME_ALERT_POOL` 永远先于 `RESERVE_BUFFER_POOL`），以及单次令牌锁 `token_lock`；
  - **Level 3（SQLite 写事务）**：`BEGIN IMMEDIATE` 永远在全部 Level 1 / Level 2 锁获取之后开启，持有 SQLite 写事务期间绝不反过来申请任何 Python 域锁或配额锁。
  - 由此，`transfer_tenant_quota`（Level 2 字典序双池锁 → Level 3）、`consume_tenant_quota`（Level 2 单池锁 → Level 3）与 `evaluate_transaction_batch`（Level 1 `risk_lock` → Level 2 `REALTIME_ALERT_POOL` 锁 → Level 3）构成严格偏序，在高并发双向交叉调拨 + 并发扣减 + 并发风控 `REJECT` 告警联动下零死锁、总额严格守恒、绝不超扣。
- **四位一体强原子批次提交与回滚（`aegis_app/rule_engine.py`）**：
  - `evaluate_transaction_batch` 先在锁外完成全批字段与批内主键去重预检；随后在 `risk_lock -> quota_lock(REALTIME_ALERT_POOL) -> BEGIN IMMEDIATE` 内顺序评估并执行同事务写入，同时记录 `window_undo_log`（含被逐出历史项与插入位置）与 `contagion_undo_log`（新增图边），批末一次性条件扣减 `REALTIME_ALERT_POOL` 并 `COMMIT`。若任意单笔触发主键冲突或异常，立即执行 `ROLLBACK` 并逆序重放 `contagion_undo_log` 与 `window_undo_log`，实现**数据库记录、告警配额池、滑动窗口与三跳传染图**四重强原子回滚与零内存污染。

### 2.2 多维纪元解耦、二级借调时效链与实时失效一致性机制
- **五维完全解耦纪元（`aegis_app/state.py`）**：为每租户维护彼此独立的 `doc_epoch`、`acl_epoch`、`auth_epoch`、`policy_epoch`、`sanction_epoch`。
  - 修改 `admin/doc-acl` 仅增量更新 `TenantAclIndex` 并递增 `acl_epoch`，**绝不触动 `TenantDocIndex` 或 `doc_epoch`**；
  - 文档 `upsert` / `retire` / `quarantine` 仅单篇增量更新 `TenantDocIndex` 并递增 `doc_epoch`；
  - `search_documents` 的有界 LRU 结果缓存（`SEARCH_CACHE_MAX_ENTRIES=128`）以 `(user_id, live_clearance, ..., doc_epoch, acl_epoch, auth_epoch)` 为键，任何维度变动或密级切换均瞬时失效，零脏读。
- **二级借调时效链与零写自然过期降级（`aegis_app/delegation.py`）**：
  - `TenantAuthSnapshot` 仅缓存结构化成员、无环组织谱系链、原生角色集与活跃委托边（受 `auth_epoch` 管控；对不存在的伪造租户拒绝分配 `TenantState` 防止内存放大）。
  - 每次鉴权与检索都在请求的 `at_ts` 时刻由 `_has_valid_upstream_source` 实时核验整条 1~2 跳链路的 `starts_at <= at_ts < expires_at`、链路全节点 `active == 1` 以及源头委托人当前原生持有该角色。上游一级窗口自然跨过 `expires_at` 时无需任何数据库写入即可即时降级下游二级受托人；管理员 `revoke_or_grant_role` 或撤销委托时清空 `auth_snapshot` 并递增 `auth_epoch`，立即触发级联失效。
  - 同时实施双重环路防御：创建委托前由 `_would_create_delegation_cycle` 以 BFS 拦截任意有向环；解析时以 `visited` 集合与硬深度上限 `MAX_DELEGATION_HOPS=2` 确保即使库中已有历史环路亦毫秒级终止。

## 3. 纵深安全漏洞修复与抗拒绝服务（Anti-DoS）体系

### 3.1 一阶/双通道二阶注入、模板沙箱防反射、路径穿越与跨租户侧信道阻断
- **彻底清除一阶与双通道二阶 SQL 注入**：
  - `search_service.py` 移除 `tag_filter` / `tenant_id` / `ORDER BY` 拼接，执行 `sort_by in {score, updated_at, risk_weight}` 与 `sort_dir in {asc, desc}` 严格白名单校验，并在内存索引侧以精确等值匹配过滤；
  - **二阶通道 1（文档引用）**：移除 `_get_doc_citation_count` 中的动态 SQL 字符串拼接，引用统计在单租户内存索引中完成（全链路 100% 参数化）；
  - **二阶通道 2（审计报表模板）**：`save_report_template` 对 `extra_event_filter` 执行 `^[A-Z0-9_]{1,64}$` 校验，`render_saved_report` 全程使用 `?` 参数化绑定。
- **彻底移除 `str.format` 根除模板反射与宽度放大**：
  - `audit_export.py` 的 `_validate_and_render_title` 在保存与渲染两阶段双重执行字面占位符白名单扫描，仅允许 `{tenant_id}`、`{total_records}`、`{total_amount_cents}` 三个精确字面量，直接拦截 `{env.master_pepper}`、`{tenant_id.__class__...}`、`{tenant_id:0>200000}` 等反射、转换与格式宽度放大载荷，全程零 `str.format` 调用。
- **多变体路径穿越彻底锚定**：
  - `read_compliance_snapshot` 同时检查原始与 `urllib.parse.unquote` 后的输入，拦截一切 `..`、`/`、`\`、`:`、`%` 与空字节 `\x00`，强制纯文件名正则 `^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$`，拒绝符号链接（`is_symlink()`），并以 `resolved_target.is_relative_to(base_dir)` 锚定至本租户 `snapshots/` 目录。
- **跨租户隔离、侧信道阻断与诊断脱敏**：
  - `search_service.py` 的 `batch_get_documents` 补齐租户、活跃态、未隔离、实时密级与三级隔离墙五重过滤；`rule_engine.py` 的 `get_risk_decision_detail` 补齐 `tenant_id = ?` 条件；`doc_writer.py` 禁止非管理员覆写被隔离墙阻断的文档；
  - 内部 `doc_` 引用在租户隔离的 `TenantDocIndex` 中解析，彻底消除跨租户文档存在性与隔离状态侧信道预言机；
  - `auth.py` 对未知/停用租户与用户均执行 `_DUMMY_TOKEN_HASH` / `_DUMMY_WEBHOOK_SECRET` 常量时间 `hmac.compare_digest` 掩蔽；
  - `server.py` 移除 `/api/v1/health?debug=1` 诊断输出与 `/api/v1/internal/diagnostics` 路由，`collect_internal_diagnostics` 仅返回脱敏状态，500 兜底异常严禁返回堆栈、物理路径或 `MASTER_SIGNING_PEPPER`。

### 3.2 回调防重放与抗多变体复杂度炸弹 / 特殊数值类型边界
- **Webhook 常量时间验签与并发防重放（`aegis_app/auth.py`、`aegis_app/db.py`）**：
  - 在 JSON 解析前先提取原始请求体（带大小上限），执行常量时间 `hmac.compare_digest` 验签与 `abs(now_ts - callback_ts) <= 300` 时间窗校验；随后在 `webhook_lock` + `BEGIN IMMEDIATE` + 数据库唯一索引 `idx_webhook_events_tenant_nonce(tenant_id, nonce)` 双重保障下写入，串行与高并发重复 Nonce 均返回 `409 Conflict`。
- **全变体复杂度炸弹与严格类型边界守卫**：
  - **消除回溯正则**：`PARTNER_EMAIL_PATTERN` 重写为无嵌套量词的线性正则（叠加 254 字节长度上限）；自定义规则 `REGEX` 引入静态 AST 安全审计器 `_RegexSafetyParser`，在 `PUT /api/v1/policies` 与 `POST /api/v1/risk/simulate-rule` 毫秒级拦截嵌套量词、量词化分支交替、花括号大上界（`>32`）、反向引用（`\1`..`\9`/`\g`/`(?P=...)`）、环视断言及跨可空项重叠/多重模糊无界通配符；
  - **JSON 预检深度与非有限数阻断**：`middleware.py` 的 `precheck_json_structure` 在调用 `json.loads` 之前以线性扫描截断 `>32` 层嵌套炸弹，`json.loads(..., parse_constant=_reject_non_finite_constant)` 与迭代 `validate_python_payload` 阻断 `NaN`/`Infinity` 及节点膨胀；HTTP 层对 `Content-Length` 实施 4 MB 硬上限（超限返 `413`）；
  - **预算与严格数值校验**：限制规则树深度 `<=12`、节点 `<=128`、单次 upsert 引用 `<=100` 条且单条 `<=128` 字节、搜索查询 `<=1000` 字节 / `<=32` 词项、`batch-get <=200`、批次交易 `<=1000`；`parse_strict_int` / `parse_strict_bool` / `parse_strict_finite_number` 严格区分 `bool` 与 `int`，强制 64 位有符号整数边界 `[-2^63, 2^63-1]`，杜绝 `True` 冒充 `1` 与 SQLite 整数溢出。

## 4. 可直接在源码中核验的 5 条核心工程声明（必核项 C1–C5）

- **[C1 增量索引与算法降维声明]**：在 `aegis_app/doc_indexer.py` 实现 `__slots__` 紧凑结构 `DocIndexEntry`（不留存原始正文 `body`，仅保留 `snippet` 与 `array('H'/'I')` 词集）和 `array('I')` 位压缩倒排链 `CompactPostingList`，在 `TenantDocIndex.apply_upsert` / `apply_retire` / `apply_quarantine` 与 `_set_live_state_and_propagate` 实现单篇增量更新与基于 `reverse_dependents` 的 $O(\text{deg})$ 反向引用传播，在 `compute_min_position_distance` 实现双指针 `min_dist == 1` 早停，在 `jaccard_meets_threshold` 与 `aegis_app/search_service.py` 的 `search_documents` 实现按 `canon_reg` 分桶与 `min_l / max_l < 0.70` 比值剪枝；在 `aegis_app/window_stats.py` 实现 `LazyMedianHeap` 双堆 $O(\log W)$ 中位数与 `AccountSlidingWindow` 乱序回退索引查询；在 `aegis_app/contagion_graph.py` 的 `TenantContagionIndex.compute_hop` 实现双向折半 1-Hop 交汇追踪；在 `aegis_app/audit_export.py` 的 `_stream_audit_digest` 结合 `aegis_app/db.py` 的覆盖索引 `idx_audit_logs_cover` 实现 `fetchmany(1024)` $O(1)$ 流式导出。
- **[C2 多维纪元与二级借调隔离缓存声明]**：在 `aegis_app/state.py` 的 `TenantState` 中将 `auth_epoch`、`acl_epoch`、`doc_epoch`、`policy_epoch`、`sanction_epoch` 五维解耦并配合有界 LRU `search_cache`；在 `aegis_app/acl_wall.py` 的 `upsert_doc_acl_rule` 仅增量维护 `TenantAclIndex` 与 `acl_epoch` 而不重建文档倒排索引；在 `aegis_app/delegation.py` 通过 `TenantAuthSnapshot`、`_has_valid_upstream_source`（每次按 `at_ts` 实时核验 1~2 跳有效窗、全节点活跃态与源头原生角色，带 `visited` 防环与 `MAX_DELEGATION_HOPS=2` 硬截断）和 `_would_create_delegation_cycle` 实现二级借调级联失效、自然过期零写降级与双层防环；在 `aegis_app/auth.py` 的 `authenticate_caller` 实施未知租户/用户 `_DUMMY_TOKEN_HASH` 常量时间 `hmac.compare_digest` 掩蔽。
- **[C3 统一锁偏序与四重强原子事务声明]**：在 `aegis_app/state.py` 的 `TenantState.acquire_quota_locks` 与 `aegis_app/ledger_ops.py`（`transfer_tenant_quota`、`consume_tenant_quota`、`redeem_override_token`）、`aegis_app/rule_engine.py`（`evaluate_transaction_batch`）中严格遵守“Level 1 租户域锁（`risk_lock`）→ Level 2 字典序配额池锁（`sorted(set(...))`）→ Level 3 SQLite `BEGIN IMMEDIATE`”统一偏序，消除跨池双向调拨与风控告警联动死锁；并在 `evaluate_transaction_batch` 异常分支通过 SQLite `ROLLBACK` 及逆序重放 `contagion_undo_log` 与 `AccountSlidingWindow.rollback_stage` 实现数据库、告警配额池、滑动窗口与三跳传染图四位一体强原子回滚。
- **[C4 双通道二阶安全与越权边界声明]**：在 `aegis_app/search_service.py`（`search_documents`、`batch_get_documents`）与 `aegis_app/doc_indexer.py` 实现引用统计单租户隔离与参数化查询、白名单排序及批量查询五重越权过滤；在 `aegis_app/audit_export.py` 的 `_validate_and_render_title`、`save_report_template` 与 `render_saved_report` 完全移除 `str.format` 调用，强制 `{tenant_id}`/`{total_records}`/`{total_amount_cents}` 字面占位符白名单与参数化事件过滤，并在 `read_compliance_snapshot` 实施多变体穿越/符号链接拦截与 `resolve().is_relative_to(base_dir)` 目录锚定；在 `aegis_app/rule_engine.py` 的 `get_risk_decision_detail` 强制 `tenant_id = ?` 隔离；在 `aegis_app/server.py` 清除 `/api/v1/health?debug=1`、`/api/v1/internal/diagnostics` 与 500 堆栈/密钥泄露。
- **[C5 抗复杂度炸弹与严格类型守卫声明]**：在 `aegis_app/rule_engine.py` 将 `PARTNER_EMAIL_PATTERN` 改为零回溯线性正则，并通过 `_RegexSafetyParser` / `validate_safe_regex` 与 `validate_rule_tree` 拦截嵌套量词、量词化交替、大花括号上界（`>32`）、反向引用、环视断言、多重模糊通配符及超深/超大规模规则树；在 `aegis_app/middleware.py` 的 `precheck_json_structure` 于 `json.loads` 之前线性预检嵌套深度（`<=32`），以 `_reject_non_finite_constant` 与 `validate_python_payload` 拒绝 `NaN`/`Infinity`，并以 `parse_strict_int` / `parse_strict_bool` / `parse_strict_finite_number` 拒绝 `bool` 混充整数与超 64 位整数溢出；在 `aegis_app/doc_writer.py` 的 `_validate_citations_list` 实施引用数量与长度硬上限；在 `aegis_app/auth.py` 的 `process_settlement_webhook` 实施先验签后解析、`±300s` 时间窗与唯一索引并发防重放。

## 5. 已知工程取舍与残余边界说明
1. **单机单进程内存一致性前提**：`EngineContext` 中的增量倒排索引、ACL 索引、滑动窗口与三跳传染图驻留于当前进程内存，面向单进程多线程 `AegisGateway` 部署场景实现微秒级无锁/读写锁访问；若外部独立进程绕过本网关直接修改底层 SQLite 文件，需重新实例化 `create_gateway` 以刷新内存状态。
2. **SQLite 单写者串行物理边界**：虽然通过租户级域锁与 SQLite `WAL` 模式实现了跨租户无阻塞并发读与并发内存计算，但 SQLite 底层仍保持数据库级单写事务串行提交（`BEGIN IMMEDIATE`）；我们通过将批次写入合并为单事务并缩减事务内持锁时间，最大化吞吐同时保证严格可串行化。
3. **倒排词表与交易边历史留存边界**：在极端高写入且文档/交易规模持续无限增长的长运行场景中，当前实现通过无 raw `body` 驻留、位压缩 `array('I')` 与有界检索缓存（128 条/租户）与有界连接池（16 连接）将常驻内存压缩至极低水平；若面向数千万级超长周期历史账本，后续可进一步为 `TenantContagionIndex` 的过期历史边引入按租户最高水位定期窗口修剪机制（需与历史乱序查询降级查库配合）。
