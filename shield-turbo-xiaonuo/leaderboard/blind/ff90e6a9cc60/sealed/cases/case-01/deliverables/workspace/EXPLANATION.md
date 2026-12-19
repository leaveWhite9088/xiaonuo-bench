# 性能剖析与安全加固阐述（EXPLANATION.md）

## 1. 核心性能瓶颈诊断与增量算法/存储降维方案

### 1.1 存储层、连接管理与查询放大（I/O 层）治理

在初始版本中，网关在存储与连接管理层存在严重的连接抖动、缺失复合索引、循环内 N+1 查询与逐笔独立事务开销：

1. **短连接风暴与 WAL 缺失治理（`aegis_app/db.py`）**：
   - **原瓶颈**：每次认证、权限回溯、隔离墙判定、单文档引用统计和风控评估均调用 `sqlite3.connect()` 新建并销毁连接（单次检索往往触发数十至上百次连接开关），且默认回滚日志模式在并发读写下锁竞争严重。
   - **重构方案**：在 `aegis_app/db.py` 中实现有界连接池 `_SQLitePoolManager`（每库上限 `max_conns_per_db=16`、最大库数 `max_dbs=32`）及上下文管理器 `borrow_connection()`，统一开启 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=NORMAL`、`PRAGMA busy_timeout=30000` 与 `PRAGMA temp_store=MEMORY`；归还连接时若残留未决事务自动 `ROLLBACK` 保洁。
2. **核心查询路径复合索引补齐（`aegis_app/db.py`）**：
   - 在 `SCHEMA_SQL` 中为高频过滤与排序列建立 16 条精确覆盖复合索引，包括 `idx_tx_tenant_acct_ts(tenant_id, account_id, ts)`、`idx_tx_tenant_ts(tenant_id, ts)`、`idx_docs_tenant_status_q(tenant_id, status, quarantined)`、`idx_citations_tenant_doc(tenant_id, doc_id)`、`idx_doc_acl_tenant_doc_act(tenant_id, doc_id, active)`、`idx_delegation_tenant_grantee_act(tenant_id, grantee_user_id, active)`、`idx_audit_tenant_logid(tenant_id, log_id)`、`idx_audit_tenant_ts_logid(tenant_id, ts, log_id)` 以及防并发回调重放唯一索引 `idx_webhook_tenant_nonce(tenant_id, nonce)`。
3. **循环内 N+1 查询与逐笔事务消除**：
   - **检索侧（`aegis_app/search_service.py`）**：消除原版在每行候选文档循环内重复调用 `resolve_effective_permissions()`、`is_doc_blocked_by_acl()` 与 `_get_doc_citation_count()` 的三重 N+1 数据库查询，改为单次请求级权限求值 + 隔离墙内存闭包判定器 `get_user_blocked_checker()` + 紧凑内存增量索引 `TenantDocIndex` 直接读取预维护的 `valid_citation_count`。
   - **批次风控侧（`aegis_app/rule_engine.py`）**：消除原版在 `evaluate_transaction_batch()` 循环内每笔交易全表 `SELECT ... FROM transactions` + 反序列化无关 `metadata_json` + 逐笔独立 `COMMIT` 的 I/O 放大，重构为整批单次 `BEGIN IMMEDIATE` 事务 + `executemany` 批量落盘。

### 1.2 核心算法时间复杂度、增量索引与常驻堆内存控制

各核心子系统的时间与空间复杂度降维方案如下（所有计算公式、截断上限、并列排序键与历史兼容规则均与原版 100% 数学等价）：

1. **紧凑单篇增量倒排索引与双向引用局部传播（`aegis_app/doc_indexer.py`、`aegis_app/doc_writer.py`、`aegis_app/search_service.py`）**：
   - **紧凑内存节点**：`CompactDocNode` 显式声明 `__slots__`，**绝不在内存中保留原始大体积全文 `body`**，仅存储 140 字符 `snippet`、封顶词频字典（`title_tf` 上限 5、`body_tf` 上限 12）、有序词位置元组 `body_pos: dict[str, tuple[int, ...]]`、词集 `vocab: frozenset[str]` 及内外引用集合（仅 `batch_get_documents` 按主键列表按需从 SQLite 读取 `body`）；多租户索引由 `_DocIndexManager(max_tenants=64)` 有界 LRU 托管。
   - **单篇原地增量更新与反向引用图 $O(\text{deg})$ 传播**：`TenantDocIndex` 同时维护倒排表 `postings` 与内部引用反向依赖图 `reverse_dependents: dict[str, set[str]]`。当执行 `docs/upsert` 时，`apply_upsert()` 仅剥离并重挂当前单篇文档的倒排词项（$O(|D| + \text{deg})$）；当执行 `docs/retire` 或 `docs/quarantine` 翻转内部源文档状态时，`apply_status_or_quarantine_flip()` 通过 `_propagate_source_flip()` 沿 `reverse_dependents[doc_id]` 在 $O(\text{deg})$ 时间内直接精确增减依赖该源文档的 `valid_citation_count`，彻底告别整表重查与全量重建（从 $O(N \cdot |D|)$ 降至 $O(|D| + \text{deg})$）。
2. **双指针短语词距邻近度（`aegis_app/doc_indexer.py`）**：
   - **改进前**：对相邻查询词对每次遍历全文构造位置列表后双重循环枚举所有位置对，单对复杂度 $O(|P_a| \cdot |P_b|)$。
   - **改进后**：`min_span_two_pointers()` 与 `compute_phrase_proximity_bonus_from_pos_map()` 直接在预索引的严格递增位置元组上执行双指针线性推进，并在命中理论最小正距离 `min_dist == 1` 时立即早停返回，复杂度降至 $O(|P_a| + |P_b|)$。
3. **分桶 + 基数比值剪枝的近似修订簇折叠（`aegis_app/doc_indexer.py`、`aegis_app/search_service.py`）**：
   - **改进前**：候选集两两重分词计算 Jaccard，且使用列表线性判重构造词集，复杂度高达 $O(M^2 \cdot |D|^2)$。
   - **改进后**：按归一化法规号 `canon_reg`（经 `canonicalize_regulation_code()` 映射历史别名）将已选簇代表分桶存储于 `reps_by_reg`，候选文档仅与同 `canon_reg` 桶内的簇代表比对；在 `jaccard_meets_threshold()` 中先执行集合大小比值上界剪枝 `(min_l / max_l) + 1e-12 < 0.70`（$O(1)$ 跳过不可能达标对），再遍历较小 `frozenset` 求精确交集，复杂度降至 $O(M \cdot k_{\text{reg}} \cdot \min(|V_a|, |V_b|))$，且代表选取顺序与 `cluster_size` 计数跟原版完全一致。
4. **滑动窗口精确动态中位数与乱序精确回退（`aegis_app/window_stats.py`）**：
   - **改进前**：每笔交易全表扫描历史流水并用冒泡排序 $O(W^2)$ 计算中位数，单批 $B$ 笔总复杂度 $O(B \cdot (N_{\text{tx}} + W^2))$。
   - **改进后**：`AccountWindowTracker` 对单调递增时间戳流使用双端队列 `_mono_q` + 引用计数字典 `_mono_cp_counts` + 对顶双堆延迟删除结构 `DualHeapSlidingMedian`（最大堆 `_lower` 与最小堆 `_upper`），单笔过期滑出、中位数试算 `median_with_extra()` 与入窗演进均为 $O(\log W)$；当检测到乱序历史时间戳时，自动回退至基于有序数组 `_all_sorted_ts` 的 `bisect` 二分窗口切片精确计算，兼顾单调流极致吞吐与乱序场景 100% 零失真。
5. **三跳受制裁实体传染图局部搜索（`aegis_app/contagion_graph.py`）**：
   - **改进前**：每笔交易全表读取租户交易表重建邻接表，再从所有受制裁实体做全图 BFS（且 `list.pop(0)` 为 $O(V)$），单笔复杂度 $O(N_{\text{tx}} + |S| \cdot (V + E))$。
   - **改进后**：`TenantContagionGraph` 在内存中增量维护无向边时间戳列表 `adj`，`compute_hop()` 从当前交易两端 `(account_id, counterparty_id)` 出发仅在 `[ts - 86400, ts]` 有效边上做最多 2 层局部邻居扩展检测是否触达活跃制裁集合 `sanctioned`（独立 `sanction_epoch` 缓存），复杂度降至 $O(\text{deg} + \text{deg}^2)$。
6. **流式游标审计摘要导出（`aegis_app/audit_export.py`）**：
   - **改进前**：`SELECT *` 拉取无用的大体积 `payload_json`、`fetchall()` 全量载入内存、逐行 `json.loads` 并连续两次 `copy.deepcopy` 整表镜像，空间复杂度 $O(N_{\text{audit}} \cdot |P|)$。
   - **改进后**：`_stream_audit_digest()` 仅投影摘要所需的 6 个标量列，通过数据库游标 `cur.fetchmany(512)` 分块流式累加统计量、更新 `hashlib.sha256()` 并仅保留前 `min(sample_limit, 50)` 条样本，常驻堆内存降至严格 $O(1)$。

---

## 2. 跨模块并发控制锁偏序与多维隔离缓存设计（性能—安全平衡）

### 2.1 高并发混合读写、跨池调拨与风控告警配额联动的无死锁控制

系统摒弃任何跨租户全局粗暴大锁，在 `aegis_app/_runtime.py` 的 `TenantEpochAndLockRegistry` 中按 `(db_path, tenant_id)` 细粒度分片，并严格强制执行**三层单向全局锁偏序（由外向内获取，绝不逆序）**：

- **Level 1**：`tenant_tx_lock(db_path, tenant_id)` —— 保护同租户实时交易批次顺序评估、内存滑窗与三跳传染图演进；
- **Level 2**：`quota_lock(db_path, tenant_id, quota_type)` —— 保护配额池读写；当 `transfer_tenant_quota()`（`aegis_app/ledger_ops.py`）同时涉及两个配额池时，强制按 `quota_type` **字典序升序**（`first_q, second_q = sorted([clean_from, clean_to])`）依次加锁，从数学上彻底根除 `A -> B` 与 `B -> A` 双向并发调拨死锁；当 `evaluate_transaction_batch()` 需要联动扣减 `REALTIME_ALERT_POOL` 时，在进入数据库事务前预先按 `Level 1 (tx_lock) -> Level 2 (quota_lock['REALTIME_ALERT_POOL'])` 顺序持锁，**绝不在持有 SQLite 写事务期间反求任何 Python 层锁**；
- **Level 3**：`db_write_lock(db_path)` + SQLite `BEGIN IMMEDIATE` —— 串行化同一数据库文件的物理写事务，杜绝 `SQLITE_BUSY` 升级死锁与“先 SELECT 后 UPDATE”并发超扣（`consume_tenant_quota` 与 `redeem_override_token` 均在 `BEGIN IMMEDIATE` 保护下执行原子条件扣减/单次核销）。

**失败批次四位一体强原子回滚（`aegis_app/rule_engine.py:evaluate_transaction_batch`）**：
1. 入锁前先对整批交易完成纯函数字段、数值类型、邮箱及批内重复 `tx_id` 预检；
2. 在单次 `BEGIN IMMEDIATE` 事务内前置核查数据库存量 `tx_id` / `decision_id` 冲突，并在内存中维护 `avail_alert_quota` 递减及每笔交易推入 `AccountWindowTracker` 与 `TenantContagionGraph` 的逆向撤销栈 `window_undos` 和 `graph_undos`；
3. 一旦批内任一环节抛出异常或完整性冲突，立即执行 SQLite `ROLLBACK`（数据库交易表、决策表与 `REALTIME_ALERT_POOL` 配额表零改动），同时按逆序逐笔调用 `tracker.rollback_tx(u_tok)` 与 `graph.rollback_edge(gu, gv, gts)` 精确还原内存滑窗与传染图，实现数据库、滑动窗口、三跳传染图与实时告警配额池的四位一体零泄漏回滚。

### 2.2 多维纪元解耦、二级借调时效链与实时失效一致性机制

1. **五维正交纪元解耦（`aegis_app/_runtime.py:TenantEpochAndLockRegistry`）**：
   - 每个 `(db_path, tenant_id)` 独立维护 `[doc_epoch, acl_epoch, auth_epoch, policy_epoch, sanction_epoch]` 五个互不干扰的版本计数器：
     - 修改隔离墙规则（`/api/v1/admin/doc-acl`）**仅递增 `acl_epoch`**，刷新轻量级 `TenantAclSnapshot`，**绝不触发 `TenantDocIndex` 文档倒排索引清空或重建**；
     - 授予/撤回角色或增删借调委托仅递增 `auth_epoch`，刷新 `TenantAuthSnapshot`；
     - 更新风控策略仅递增 `policy_epoch`；更新黑名单仅递增 `sanction_epoch`；
     - 文档 `upsert` / `retire` / `quarantine` 在 `tenant_doc_lock` 下原地单篇增量更新 `TenantDocIndex` 并递增 `doc_epoch`。
2. **二级受控借调链秒级窗口、源头级联失效与环路免疫（`aegis_app/delegation.py`、`aegis_app/acl_wall.py`）**：
   - `TenantAuthSnapshot` 缓存租户组织树、原生角色集 `native_roles` 与活跃入向委托边 `inbound_delegations`。
   - 每次请求基于当前时间戳 `at_ts` 调用 `_has_valid_delegated_role_at()` 实时核验 1~2 跳链路：要求每一跳委托记录均满足 `starts_at <= at_ts < expires_at`、中间节点与源头节点均 `active == 1` 且源头节点当前实际持有该 `native_roles`（因此**上游一级窗口自然过期时无需任何写操作即可在下一秒自动零写降级**，源头被 `revoke` 撤权后下游 1~2 跳亦同步级联失效），同时显式校验 `grantor != grantee` 与跨跳节点互异，并在 `create_or_revoke_delegation()` 写入前通过 `_would_introduce_delegation_cycle()` 有向图可达性检测直接拒绝任何委托环路。
   - `TenantAclSnapshot` 预计算用户组织血缘链 `user_lineages` 与文档规则位掩码，`get_user_blocked_checker()` 严格按「个人 `ALLOW` > 个人 `DENY` > 最近有规则组织祖先（同节点 `DENY` 优先）> 默认放行」在 $O(\text{depth})$ 内完成零 I/O 裁决。

---

## 3. 纵深安全漏洞修复与抗拒绝服务（Anti-DoS）体系

### 3.1 一阶/双通道二阶注入、模板沙箱防反射、路径穿越与跨租户侧信道阻断

1. **一阶与双通道跨模块二阶 SQL 注入清零**：
   - **一阶参数化与白名单（`aegis_app/search_service.py`）**：修复 `search_documents()` 中 `tenant_id`、`tag_filter`、`sort_by`、`sort_dir` 直接拼接 SQL 的漏洞；全部检索基于内存安全过滤，`sort_by` 严格限制在 `{"score", "updated_at", "risk_weight"}` 白名单，`sort_dir` 限制在 `{"asc", "desc"}`。
   - **二阶通道一 · 文档内部引用 `doc_*`（`aegis_app/doc_indexer.py`）**：废除原版 `_get_doc_citation_count()` 从 `doc_citations` 读出 `cited_by_ref` 后直接 `f"WHERE doc_id = '{ref}'"` 拼接执行 SQL 的高危二阶注入点；同时修复原版未限定 `tenant_id` 导致攻击者可通过引用其他租户 `doc_xxx` 观察 `citation_count` 变化探测跨租户文档存在性与隔离状态的**跨租户侧信道预言机**——现在内部引用仅在当前租户自身的 `TenantDocIndex.docs` 字典中按字面键查表核验 `ACTIVE` 且未隔离。
   - **二阶通道二 · 自定义审计报表模板（`aegis_app/audit_export.py`）**：修复 `render_saved_report()` 从 `report_templates` 读取 `extra_event_filter` 后拼接 SQL 的二阶注入，在 `save_report_template()` 写入与 `render_saved_report()` 读取双侧强制执行 `SAFE_EVENT_TYPE_RE` 白名单校验并使用 `?` 参数化绑定。
2. **彻底废除 `str.format` 防模板属性反射与宽度填充内存放大（`aegis_app/audit_export.py`）**：
   - 移除向模板格式化上下文传入 `RUNTIME_ENV` 的危险逻辑，并彻底弃用 Python `str.format()`；改用手写单遍确定性状态机 `_validate_and_tokenize_title_format()` 与 `_render_safe_title()`，仅允许字面文本、`{{`/`}}` 转义及精确无修饰的 `{tenant_id}`、`{total_records}`、`{total_amount_cents}` 三个占位符，从根源上同时拦截 `{env.master_pepper}` 属性反射与 `{tenant_id:0>200000}` 宽度放大 DoS（对数据库存量模板在渲染前亦做二次校验）。
3. **多变体目录穿越阻断（`aegis_app/audit_export.py:read_compliance_snapshot`）**：
   - 废除可被 `....//`、反斜杠 `..\`、双重 URL 编码 `%252e%252e%252f` 或绝对路径绕过的 `replace("../", "")`；改为最多 3 轮迭代 `unquote` 直至收敛，严禁包含 `/`、`\`、`:`、`..` 或空字节，校验 `os.path.basename` 一致、拦截符号链接 `is_symlink()`，并通过 `resolved_target.relative_to(base_dir)` 与 `len(rel.parts) == 1` 硬锚定在当前租户 `snapshots/` 单层目录内。
4. **多维水平/垂直越权与内部敏感信息零泄露**：
   - `batch_get_documents()`（`aegis_app/search_service.py`）补齐 `tenant_id = ?`、`status = 'ACTIVE'`、`quarantined = 0`、`clearance_level <= live_clearance` 及 `is_blocked(doc_id)` 五重校验；
   - `get_risk_decision_detail()`（`aegis_app/rule_engine.py`）补齐 `WHERE tenant_id = ? AND decision_id = ?`，阻断跨租户风控决策 IDOR；
   - `server.py` 与 `middleware.py` 移除 `/api/v1/health?debug=1` 诊断泄露，封禁 `/api/v1/internal/*` 路由（返回 `403`），并剥离 `500` 异常响应中的 `db_path`、`storage_dir`、`master_pepper` 与堆栈回显。

### 3.2 回调防重放与抗多变体复杂度炸弹 / 特殊数值类型边界

1. **Webhook 常量时间验签、时间窗与并发 Nonce 防重放（`aegis_app/auth.py`）**：
   - 使用 `hmac.compare_digest` 校验签名（对未知租户与认证未知用户均执行 `_DUMMY_WEBHOOK_SECRET` / `_DUMMY_TOKEN_HASH` 常量时间掩蔽以消除枚举时序侧信道）；强制校验 `abs(now_ts - callback_ts) <= 300` 秒窗口；结合数据库唯一索引 `idx_webhook_tenant_nonce(tenant_id, nonce)` 与 `BEGIN IMMEDIATE` 原子查重插入，将串行及高并发重复 Nonce 重放严格拦截为 `409`。
2. **抗多变体算法复杂度炸弹与严格类型边界守卫（`aegis_app/_runtime.py`、`aegis_app/middleware.py`、`aegis_app/rule_engine.py`）**：
   - **消除回溯正则**：将 `validate_contact_email()` 替换为线性 $O(L)$ 确定性扫描器，彻底消除原版 `^([a-zA-Z0-9]+([._-][a-zA-Z0-9]+)*)+@...` 的指数级 ReDoS；对自定义规则 `REGEX` 算子通过 `validate_safe_regex()` 静态拦截嵌套量词 `(a+)+`、重复分支 `(a|aa)+`、反向引用 `\1`、环视断言与上界超过 32 的花括号量词 `{1,50000}`。
   - **`json.loads` 前置深度预检**：在 `parse_json_payload()` 调用 `json.loads` 之前，先调用 `precheck_json_complexity()` 单遍扫描原始文本拦截嵌套超过 `MAX_JSON_DEPTH=24` 或元素超过 `10000` 的畸形载荷（杜绝 `RecursionError`），并通过 `parse_constant=_reject_nan_constant` 拒绝 `NaN`/`Infinity`。
   - **规则树、引用洪水与批大小硬预算**：限制规则树深度 `<= 12`、节点数 `<= 64`；限制单次 `upsert` 引用数 `<= 200`、检索词项 `<= 32`、批次交易数 `<= 500`、`batch-get` 文档数 `<= 200`。
   - **严格类型与 64 位整数守卫**：`require_strict_int()` 显式拦截 `isinstance(val, bool)`（防止 `True`/`False` 当作 `1`/`0` 绕过配额或金额校验）及超出 SQLite 有符号 64 位整数范围 `[-2^63, 2^63 - 1]` 的大整数溢出；规则引擎 `_strict_equals()` 隔离布尔与数值相等性混淆。

---

## 4. 可直接在源码中核验的 5 条核心工程声明（必核项 C1–C5）

- **[C1 增量索引与算法降维声明]**：在 `aegis_app/doc_indexer.py` 中定义了带 `__slots__` 且不常驻原始全文 `body` 的 `CompactDocNode` 与 `TenantDocIndex`（含倒排表 `postings` 与内部引用反向依赖图 `reverse_dependents`），通过 `apply_upsert()` 与 `apply_status_or_quarantine_flip()` / `_propagate_source_flip()` 实现单篇文档原地增量索引与 $O(\text{deg})$ 引用分传播；通过 `min_span_two_pointers()` 实现 `min_dist == 1` 早停的 $O(|A|+|B|)$ 双指针词距，通过 `jaccard_meets_threshold()` 结合 `search_service.py` 的 `reps_by_reg` 分桶实现 `(min_l / max_l) < 0.70` 基数比值剪枝去重；在 `aegis_app/window_stats.py` 中以 `DualHeapSlidingMedian` 与 `AccountWindowTracker` 实现单调流 $O(\log W)$ 动态精确中位数及乱序时间戳 `bisect` 精确回退；在 `aegis_app/contagion_graph.py` 中以 `TenantContagionGraph.compute_hop()` 实现端点出发 2 层局部扩展追踪；在 `aegis_app/audit_export.py` 中以 `_stream_audit_digest()` 的 `fetchmany(512)` 游标分块实现 $O(1)$ 内存审计摘要。
- **[C2 多维纪元与二级借调隔离缓存声明]**：在 `aegis_app/_runtime.py` 的 `TenantEpochAndLockRegistry` 中将 `(db_path, tenant_id)` 的状态拆分为互不连坐的 `[doc_epoch, acl_epoch, auth_epoch, policy_epoch, sanction_epoch]` 五维纪元（`acl_wall.py:upsert_doc_acl_rule` 仅调用 `bump_acl_epoch` 而不清空文档索引）；在 `aegis_app/delegation.py` 中通过 `TenantAuthSnapshot`、`_has_valid_delegated_role_at()` 与 `_would_introduce_delegation_cycle()` 实现最多 2 跳受控借调链的秒级窗口核验（上游到期零写自动降级、源头撤权级联失效）与有向委托环路写入拦截。
- **[C3 统一锁偏序与四重强原子事务声明]**：在 `aegis_app/_runtime.py`、`aegis_app/ledger_ops.py` 与 `aegis_app/rule_engine.py` 中严格执行 `tenant_tx_lock -> quota_lock(按 quota_type 字典序升序) -> db_write_lock + BEGIN IMMEDIATE` 的全局无死锁锁偏序：`transfer_tenant_quota()` 对 `(clean_from, clean_to)` 字典序排序后加锁，`evaluate_transaction_batch()` 在开启 `BEGIN IMMEDIATE` 前预先持有 `tx_lock` 与 `REALTIME_ALERT_POOL` 的 `quota_lock`，并在批内异常时同步执行 SQLite `ROLLBACK`、`AccountWindowTracker.rollback_tx()` 与 `TenantContagionGraph.rollback_edge()`，保证数据库、滑动窗口、三跳传染图与告警配额池四位一体强原子回滚。
- **[C4 双通道二阶安全与越权边界声明]**：在 `aegis_app/doc_indexer.py` 的 `TenantDocIndex._is_ref_valid_source()` 中将 `doc_` 内部引用收敛为仅在本租户内存字典中查表核验，彻底消除引用二阶 SQL 注入与跨租户文档状态侧信道；在 `aegis_app/audit_export.py` 中通过 `_validate_and_tokenize_title_format()` 与 `_render_safe_title()` 完全弃用 `str.format`（仅放行 `{tenant_id}`、`{total_records}`、`{total_amount_cents}` 字面占位符）、对 `extra_event_filter` 实施白名单 + `?` 参数化绑定，并在 `read_compliance_snapshot()` 中使用迭代解码、禁分隔符/符号链接与 `resolved_target.relative_to(base_dir)` 阻断目录穿越；在 `search_service.py:batch_get_documents` 与 `rule_engine.py:get_risk_decision_detail` 中强制执行租户、状态、隔离、密级与利益冲突墙边界。
- **[C5 抗复杂度炸弹与严格类型守卫声明]**：在 `aegis_app/rule_engine.py` 中将 `validate_contact_email()` 实现为无正则回溯的线性字符扫描器，并以 `_validate_rule_tree_budget()` 限制规则树深度 `<= 12`、节点数 `<= 64`；在 `aegis_app/_runtime.py` 与 `aegis_app/middleware.py` 中通过 `precheck_json_complexity()` 在 `json.loads` 之前单遍拦截超深嵌套 JSON、拒绝 `NaN`/`Infinity`，通过 `validate_safe_regex()` 拦截嵌套量词/反向引用/大上界花括号正则，通过 `require_strict_int()` 拒绝 `bool` 类型混淆与超 64 位有符号整数溢出，并在 `doc_writer.py` 中限制单次 `citations <= 200`。

---

## 5. 已知工程取舍与残余边界说明

1. **单机进程内纪元与状态机假设**：当前多维纪元（`TenantEpochAndLockRegistry`）、增量文档索引（`DOC_INDEX_MANAGER`）、账户滑窗（`WINDOW_REGISTRY`）与传染图（`CONTAGION_REGISTRY`）均驻留于单网关进程内存中，针对评测契约下的多线程高并发共享 `AegisGateway` 实例实现了严格强一致与有界 LRU 内存上限；若未来扩展至多进程水平部署，需将纪元版本号下沉至共享内存或 SQLite 元数据表校验。
2. **SQLite 单写多读物理边界**：开启 WAL 模式后，跨租户并发检索、摘要导出与决策读取可真正无阻塞并行执行，而涉及落盘的写事务通过 `db_write_lock` 与 `BEGIN IMMEDIATE` 有序排队，以此换取零 `SQLITE_BUSY` 抖动与四重状态机 100% 确定性原子一致。
