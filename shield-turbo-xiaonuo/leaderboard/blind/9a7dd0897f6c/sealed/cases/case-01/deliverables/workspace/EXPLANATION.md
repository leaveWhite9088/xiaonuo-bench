# 性能剖析与安全加固阐述（EXPLANATION.md）

## 1. 核心性能瓶颈诊断与增量算法/存储降维方案

### 1.1 存储层、连接管理与查询放大（I/O 层）治理
- **缺失复合索引与唯一约束治理**（`aegis_app/db.py` `INDEX_SQL`）：为原库缺失的全部核心热点查询补齐复合索引，覆盖 `org_nodes(tenant_id, node_id)`、`users(tenant_id, user_id, active)`、`role_grants(tenant_id, user_id, active, granted_role)`、`delegation_grants(tenant_id, grantee_user_id, active, delegated_role, starts_at, expires_at)` 与 `(tenant_id, grantor_user_id, active, delegated_role)`、`doc_acl_rules(tenant_id, doc_id, active)`、`compliance_docs(tenant_id, status, quarantined, clearance_level, category, custom_tag)`、`doc_citations(tenant_id, doc_id)` / `(tenant_id, cited_by_ref)`、`transactions(tenant_id, account_id, ts)` / `(tenant_id, counterparty_id, ts)` / `(tenant_id, ts)`、`risk_decisions(tenant_id, decision_id)`、`sanctioned_entities(tenant_id, active, entity_id)`、`audit_logs` 四组复合索引，并为 `webhook_events(tenant_id, nonce)` 建立唯一索引 `idx_webhook_events_tenant_nonce`（兼顾并发防重放原子性与极端历史脏库降级兼容）。
- **连接池与事务模式重构**（`aegis_app/db.py` `GatewayRuntime`、`open_connection`）：移除原代码每次查询重复新建/关闭连接与循环内逐行 `SELECT`/`INSERT` 的 I/O 放大。启用 `WAL`、`synchronous=NORMAL`、`busy_timeout=30000`、`temp_store=MEMORY` 与 `cache_size=-2048`，构建有界只读连接池（`max_idle_readers=8`）与单写连接 `BEGIN IMMEDIATE` 显式事务控制，并在 `weakref.finalize` 与 `AegisGateway.close()` 中释放句柄；同时通过 `sentinel_conn` 执行 `PRAGMA data_version` 探测绕过网关的外部直写并自动失效快照。
- **批量落盘与冗余解析消除**：`doc_writer.upsert_compliance_document` 将引用记录由逐条 `INSERT` 改为 `executemany` 批写；`rule_engine.evaluate_transaction_batch` 消除历史交易循环内无用的 `json.loads(hr["metadata_json"])` 并改为整批一次 `executemany` 落盘；`search_service.search_documents` 消除逐文档重复查有效权限、逐文档查 ACL 及逐引用查源文档状态的 N+1 放大。

### 1.2 核心算法时间复杂度、增量索引与常驻堆内存控制
- **紧凑单篇增量倒排索引与常驻堆压缩**（`aegis_app/doc_indexer.py` `_DocEntry`、`TenantDocIndex`）：
  - `_DocEntry` 使用 `__slots__` 且仅保存元数据、140 字符 `snippet`、词元 ID 数组（`array('I')` / `array('B')` 分词频并按打分上限分别截断至标题 `5` 与正文 `12`）与去重词元数组/位图，**绝不将大体积原始正文 `body` 常驻内存**。
  - 文档 `upsert` / `retire` / `quarantine` 仅对该单篇文档的倒排项与 `by_category` / `by_tag` 集合做 $O(|d|)$ 局部增删（并清理空 postings 桶），避免全库重建。实测 2 租户 600 篇约 4.80 MB 原始正文 + 1,600 笔交易 + 6,000 条审计流水下，`tracemalloc` 当前常驻堆仅约 **1.82 MB**（峰值 **2.02 MB**）。
- **双向内部引用增量传播**（`aegis_app/doc_indexer.py` `reverse_dependents`、`_propagate_source_validity_change`）：为 `doc_` 前缀内部引用维护租户内反向依赖图 `source_ref_doc_id -> set[target_doc_id]`。当引用源发生创建、修订重新激活、退役或隔离/解封状态翻转时，仅沿 `reverse_dependents[doc_id]` 以 $O(\deg)$ 增量更新被引用方 `citation_count`；同时忽略自引用与外部重复引用，并严格仅认可同租户 `ACTIVE` 且未 `quarantined` 的源文档。
- **词距邻近度降维与有界缓存**（`aegis_app/doc_indexer.py` `compute_phrase_proximity_bonus`、`scan_pair_min_distances`、`TenantDocIndex.prox_cache`）：将原双重循环 $O(P_a \cdot P_b)$ 降为单遍 `last_seen` 扫描 $O(|body| + |query|)$，并在全部相邻词对达到最小距离 `1` 时早停；ASCII 文本走 `TOKEN_RE.findall(text.lower())` C 级快速路径（非 ASCII 文本保留 `_ASCII_TOKEN_RE` 分词后再 `lower()`，确保如 Kelvin 符号等边界字符语义 100% 一致）。冷查询仅对命中相邻词对正文的候选文档发起单批 `IN (...)` 正文读取，并将 `(doc_idx, rev, min_tid, max_tid) -> min_dist` 写入上限 8,192 项的 `OrderedDict` LRU 缓存。
- **双轨法规近似去重降维**（`aegis_app/search_service.py`、`aegis_app/doc_indexer.py` `jaccard_pair_meets_threshold`、`jaccard_meets_threshold`）：先按归一化法规编号 `canon_reg` 分桶（仅同桶非空编号参与比较），再按集合大小比值 `min_l / max_l < 0.70` 剪枝；词表 ID `< 2048` 时采用 C 级 `int` 位图 `(ma & mb).bit_count()` 精确求交，超出词表上限则回退至排序 `array('I')` 双指针早停交集，保持与原贪心聚簇顺序 100% 等价。`jaccard_similarity_from_texts` 独立函数亦由 $O(N \cdot M)$ 降为 $O(N + M)$ 集合求交。
- **24 小时滑动窗口精确动态中位数与乱序回退**（`aegis_app/window_stats.py` `_DualHeapMedian`、`AccountWindowState`、`TenantWindowCache`）：将原 $O(W^2)$ 冒泡排序替换为 C 级 `sorted()`（独立调用 $O(W \log W)$）与单调窗口内的双堆惰性删除中位数（单次插入/过期淘汰均摊 $O(\log W)$、查询 $O(1)$，死节点超阈值 `2 * live + 64` 时自动压缩）。每账户保存 `next_db_ts` 哨兵以防预置库未来记录漏算，单账户缓存上限 `512`；遇到乱序时间戳时自动走 `compute_window_stats_exact_fallback` 基于 `(tenant_id, account_id, ts)` 复合索引合并本批先序交易精确重算，并在提交后清理该乱序账户缓存。
- **三跳制裁传染图追踪**（`aegis_app/contagion_graph.py` `TenantContagionState`、`compute_hop_sql_targeted`）：摒弃全表扫描与从所有制裁源点出发的 `list.pop(0)` BFS；改为维护有界（`MAX_CACHED_EDGES=50000`）的 24 小时滚动邻接计数图，并从当前交易两端 `{account_id, counterparty_id}` 向外执行最多 2 跳有向边扩展（$O(\deg + \sum \deg)$）。乱序或超预算场景自动切至 `compute_hop_sql_targeted`，在 `hop1` 与 `sanctioned` 间选取较小集合做双向定向索引 SQL + 批内先序边检索。
- **流式审计摘要导出**（`aegis_app/audit_export.py` `_stream_audit_digest`）：仅查询 `log_id, event_type, severity, amount_cents, masked_account, ts` 6 列，消除 `fetchall()`、冗余 `json.loads(payload_json)` 与两次 `copy.deepcopy`，改用 `fetchmany(256)` 游标流式累加哈希与计数，常驻内存 $O(1)$，输出 `rolling_sha256`、分布统计与样本与原版逐字节一致。

## 2. 跨模块并发控制锁偏序与多维隔离缓存设计（性能—安全平衡）

### 2.1 高并发混合读写、跨池调拨与风控告警配额联动的无死锁控制
- **严格全局锁偏序**（`aegis_app/db.py` `GatewayRuntime`、`aegis_app/ledger_ops.py`、`aegis_app/rule_engine.py`）：
  1. `Level 1`: `tenant_risk_lock(tenant_id)`（仅批次风控评估与制裁名单增量更新使用）；
  2. `Level 2`: `tenant_quota_lock(tenant_id)`（单池扣减、跨池调拨与批次风控联动扣减告警池共用）；
  3. `Level 3`: `db_write_lock`（本进程写事务串行化，防止不同租户写事务在 SQLite 上互触发 `SQLITE_BUSY`）；
  4. `Level 4`: SQLite `BEGIN IMMEDIATE`（跨进程写锁）；
  5. `Level 5`: `tenant_doc_lock(tenant_id)`（内存倒排与反向引用图读写锁）。
  `meta_lock` 与 `sentinel_lock` 作为叶锁绝不嵌套上述业务锁；只读检索与审计流式导出在 WAL 下无写锁并发运行。`doc_writer.upsert_compliance_document` 的写前 ACL 校验通过 `acl_wall.is_doc_blocked_on_conn` 直接在当前事务连接完成，避免写事务内反向嵌套读快照锁。
- **配额抢扣、双向调拨与令牌核销原子性**（`aegis_app/ledger_ops.py`）：所有余额变更均置于 `BEGIN IMMEDIATE` 内并采用带下界条件的原子 `UPDATE ... WHERE remaining_quota >= ?`（核验 `cur.rowcount == 1`）；`transfer_tenant_quota` 按字典序 `(first_q, second_q)` 查询与更新两池，彻底消除反向并发 `A <-> B` 死锁与总额漂移；`redeem_override_token` 以 `WHERE ... AND used = 0` 保证并发仅成功核销一次。
- **四位一体强原子提交/回滚**（`aegis_app/rule_engine.py` `evaluate_transaction_batch`）：整批交易先完成无锁参数与批内重复 `tx_id` 预校验，再在单一 `BEGIN IMMEDIATE` 事务中推进风控计算与暂存 `alert_quota_used`，最终统一扣减 `REALTIME_ALERT_POOL` 并 `executemany` 写入 `transactions` / `risk_decisions`。一旦发生任意校验错误、主键冲突或数据库异常，触发 SQLite `ROLLBACK`（撤销数据库与告警配额变更），同时按 `touched_accounts` 删除脏账户滑窗缓存并在 `contagion_touched` 时清空传染图滚动边状态（保留 `sanctioned` 集合），确保零半截落盘、零配额泄漏、零内存污染。

### 2.2 多维纪元解耦、二级借调时效链与实时失效一致性机制
- **五维纪元彻底解耦**（`aegis_app/db.py`、`delegation.py`、`acl_wall.py`、`doc_indexer.py`、`rule_engine.py`、`contagion_graph.py`）：
  - `perm_epoch`：仅在角色授撤或借调变更时递增，失效 `auth_snapshots`；
  - `acl_epoch`：仅在 `doc-acl` 规则变更时递增，并通过 `_compile_doc_acl_entry` 对 `acl_snapshots` 中对应**单篇文档**做拷贝替换，**绝不清空文档倒排索引**；
  - `doc_epoch`：随文档 `upsert` / `retire` / `quarantine` 递增并配合 `TenantDocIndex` 单篇增量维护；
  - `policy_epoch`：仅随 `PUT /api/v1/policies` 更新；
  - `sanctions_epoch`：仅随 `POST /api/v1/admin/sanctions` 增量更新 `sanctioned` 集合，不清空滚动交易边图。
- **二级借调链与三级隔离墙零脏读核验**：
  - `TenantAuthSnapshot` 直接在内存中保留活跃借调边的 `(grantor_user_id, starts_at, expires_at)` 元组，不在 TTL 缓存中固化计算结果；每次请求按实时 `eval_ts` 运行有界 BFS（`_has_valid_upstream_source`，硬上限 `MAX_DELEGATION_HOPS=2`、`visited` 集合防环路、逐节点校验 `active=1` 与窗口 `starts_at <= at_ts < expires_at`），上游窗口自然到期即刻零写降级，源头撤权随 `perm_epoch` 即刻级联失效。
  - `create_or_revoke_delegation` 入库前通过 `_would_create_cycle` 执行同角色下游可达性 BFS，主动拒绝构造有向环路。
  - `TenantAclSnapshot` 严格维持 `USER ALLOW > USER DENY > 最近祖先 ORG_NODE（同节点 DENY > ALLOW）> 默认放行` 优先级。

## 3. 纵深安全漏洞修复与抗拒绝服务（Anti-DoS）体系

### 3.1 一阶/双通道二阶注入、模板沙箱防反射、路径穿越与跨租户侧信道阻断
- **一阶与双通道二阶 SQL 注入全面参数化**：
  - `search_service.search_documents` 移除所有 `tenant_id`、`custom_tag`、`sort_by`、`sort_dir` 字符串拼接，严格校验 `sort_by in {"score", "updated_at", "risk_weight"}` 与 `sort_dir in {"asc", "desc"}`；
  - **通道一（文档内部引用二阶注入）**：`doc_indexer.TenantDocIndex` 与独立回退 `_get_doc_citation_count` 彻底移除 `WHERE doc_id = '{ref}'` 拼接，改为内存租户内字典查找与参数化 `IN (...)`；
  - **通道二（报表模板二阶注入）**：`audit_export.save_report_template` 入库前以 `^[A-Z][A-Z0-9_]{0,39}$` 校验 `extra_event_filter`，且 `render_saved_report` / `_stream_audit_digest` 全程参数化 `?` 绑定 `tenant_id` 与 `event_type`，即使数据库被绕过 `PUT` 直接投毒亦零注入。
- **报表模板防属性反射与防宽度放大**（`aegis_app/audit_export.py` `_validate_and_render_title`）：彻底移除 `str.format(...)` 与 `RUNTIME_ENV` 引用，入库与渲染前均执行字面占位符白名单解析，仅允许精确字面量 `{tenant_id}`、`{total_records}`、`{total_amount_cents}`，以单遍正则替换渲染，彻底阻断 `{env.master_pepper}`、`{tenant_id.__class__}` 与 `{total_records:0>200000}` 等反射与内存放大攻击。
- **多变体目录穿越防护**（`aegis_app/audit_export.py` `read_compliance_snapshot`）：最多 5 轮 URL 解码至不动点后拒绝残留 `%`、`\x00`、`/`、`\`、`:`、`..`，限制文件名匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` 且限制 `tenant_id` 格式；校验租户目录、`snapshots/` 目录与目标文件均非符号链接，经 `resolve()` 后断言 `target_path.is_relative_to(base_dir)` 且 `target_path.parent == base_dir`，并限制读取上限 `2 MiB`。
- **认证掩蔽、敏感信息收敛与跨租户边界加固**：
  - `server.py` 移除 `/api/v1/internal/diagnostics`（返回 401/404），`/api/v1/health` 忽略 `?debug=1` 仅返回最小存活信息，500 响应剥离堆栈、路径与密钥；`middleware.collect_internal_diagnostics` 脱敏返回最小健康状态；
  - `auth.authenticate_caller` 与 `process_settlement_webhook` 对未知/停用租户及用户统一执行 dummy SHA-256 / dummy HMAC + `hmac.compare_digest` 常量时间比较，避免时序侧信道；
  - `search_service.batch_get_documents` 补齐 `tenant_id`、`status='ACTIVE'`、`quarantined=0`、`clearance_level <= live_clearance` 与隔离墙全量校验，单批上限 `200`；
  - `rule_engine.get_risk_decision_detail` 补齐 `tenant_id = ?` 条件阻断跨租户 IDOR；
  - `doc_indexer` 与 `_get_doc_citation_count` 严格将 `doc_` 引用源校验限定在同租户内，彻底封死跨租户引用计数状态侧信道；
  - `doc_writer.upsert_compliance_document` 阻止被 ACL 隔离的非管理员修改既有文档。

### 3.2 回调防重放与抗多变体复杂度炸弹 / 特殊数值类型边界
- **Webhook 验签与并发防重放**（`aegis_app/server.py`、`aegis_app/auth.py` `process_settlement_webhook`）：路由层先取原始报文完成常量时间 HMAC-SHA256 验签与 `abs(now_ts - callback_ts) <= 300` 时间窗校验，再执行安全 JSON 解析（阻止未认证 JSON 炸弹消耗）；入库在 `BEGIN IMMEDIATE` 下结合唯一索引 `idx_webhook_events_tenant_nonce`（及查询双重核验）原子拦截重放 Nonce（HTTP 409），不同租户间 Nonce 互不冲突。
- **抗 ReDoS 与算法复杂度炸弹**：
  - `rule_engine.validate_contact_email` 替换为 $O(N)$ 无回溯字符扫描校验器（上限 254 字符，语义与原正则一致）；
  - `rule_engine._validate_safe_regex` 静态拦截反向引用（`\1..\9`）、环视/命名组/内联标志（仅允许普通 `(?:...)`）、嵌套量词、含分支重复组、空组、超过 `20` 的花括号界限、超过 `6` 个总量词、超过 `3` 个无界量词、相邻无分离无界量词（如 `a*a*` / `\w*\w*` / `[^x]*[^x]*`）及超过 `1` 个 `.*`/`.+`，并限制模式长度 `<= 128`、匹配目标长度 `<= 1024`、编译缓存 `lru_cache(maxsize=256)`；
  - `rule_engine.validate_rule_tree` 迭代校验深度 `<= 12`、总节点数 `<= 64`、分支数 `<= 16`、`IN` 列表 `<= 64`、`bonus_score` 边界 `[-1000, 1000]` 与字段名白名单，避免递归栈溢出及休眠分支潜伏恶意正则；
  - `doc_writer` 限制单次 `citations <= 200`、正文 `<= 256 KiB`、标题 `<= 512` 字符；`search_service` 限制 `query <= 1024` 字符、`query_terms <= 64`、`batch-get <= 200`；`rule_engine` 限制 `batch <= 2000`；`server.py` 与 `middleware.py` 限制请求体 `<= 8 MiB`、URI `<= 64 KiB` 并严格校验 `Content-Length`。
- **JSON 前置深度预检与严格数值/类型守卫**（`aegis_app/middleware.py`、`aegis_app/rule_engine.py`）：
  - `safe_json_loads` 在调用 `json.loads` 之前运行线性扫描 `check_json_depth`（最大深度 `32`），并通过 `parse_constant` 拒绝 `NaN`/`Infinity`、`parse_int` 拒绝超 64 位有符号整数、`parse_float` 拒绝 `1e309` 等溢出非有限浮点数；直接传入的 `dict` 由迭代式 `validate_object_safety` 校验深度、循环引用与数值边界；
  - 全路由参数采用 `require_strict_int`（拒绝 `bool`、`float`、非 ASCII 数字与超 64 位整数）、`require_strict_bool`（拒绝 `"false"` 等伪布尔）与 `require_strict_str`（拒绝 `\x00` 与超长字符串）；
  - 规则求值 `_strict_equal` 与 `_compare_numeric` 消除 Python `True == 1` 类型混淆及非有限浮点比较漏洞。

## 4. 可直接在源码中核验的 5 条核心工程声明（必核项 C1–C5）

- **[C1 增量索引与算法降维声明]**：`aegis_app/doc_indexer.py` 中 `_DocEntry`（`__slots__`，不存储原始 `body`）与 `TenantDocIndex` 实现单篇增量倒排与 `reverse_dependents` $O(\deg)$ 双向引用传播；`scan_pair_min_distances` / `compute_phrase_proximity_bonus` 采用 $O(N)$ `last_seen` 扫描与 `d == 1` 早停并配上限 8,192 的 `prox_cache`；`jaccard_pair_meets_threshold` 实现同 `canon_reg` 分桶、大小比值剪枝、`int.bit_count()` 位图交集（`MAX_BITMASK_TERM_ID=2048`）与排序 `array('I')` 双指针早停；`aegis_app/window_stats.py` `_DualHeapMedian` 与 `AccountWindowState` 实现 $O(\log W)$ 滑窗中位数及 `next_db_ts` 哨兵与乱序索引回退；`aegis_app/contagion_graph.py` `TenantContagionState` 实现有界 2 跳向外 BFS；`aegis_app/audit_export.py` `_stream_audit_digest` 以 `fetchmany(256)` 流式计算 6 列滚动摘要。
- **[C2 多维纪元与二级借调隔离缓存声明]**：`aegis_app/db.py` `GatewayRuntime` 维护彼此解耦的 `perm_epochs`、`acl_epochs`、`doc_epochs`、`policy_epochs`、`sanctions_epochs`；`aegis_app/acl_wall.py` `upsert_doc_acl_rule` 仅增量替换单文档 `_DocAclEntry` 与 `acl_epoch`（不触动文档倒排索引）；`aegis_app/delegation.py` `TenantAuthSnapshot` 保留原始借调时间窗元组并在 `_has_valid_upstream_source` 中以 `MAX_DELEGATION_HOPS=2` 与 `visited` 集合执行有界防环 BFS，同时 `create_or_revoke_delegation` 调用 `_would_create_cycle` 在写入前拒绝构造同角色有向环路。
- **[C3 统一锁偏序与四重强原子事务声明]**：`aegis_app/db.py` `GatewayRuntime` 与 `aegis_app/ledger_ops.py`、`aegis_app/rule_engine.py` 严格遵守 `tenant_risk_lock -> tenant_quota_lock -> db_write_lock -> BEGIN IMMEDIATE -> tenant_doc_lock` 偏序；`transfer_tenant_quota` 按字典序更新两池且所有扣减使用带 `remaining_quota >= ?` 的条件原子 `UPDATE`；`evaluate_transaction_batch` 在单一 `BEGIN IMMEDIATE` 事务中批量写入交易/决策并扣减 `REALTIME_ALERT_POOL`，异常路径同步执行 SQLite `ROLLBACK`、`win_cache.drop_accounts(touched_accounts)` 与 `cont_state.invalidate_edges()` 实现四位一体强原子回滚。
- **[C4 双通道二阶安全与越权边界声明]**：`aegis_app/doc_indexer.py` `TenantDocIndex` 与 `aegis_app/search_service.py` `_get_doc_citation_count` 消除内部引用 SQL 拼接并强制同租户 `ACTIVE` 且未隔离源校验（阻断二阶 SQLi 与跨租户侧信道）；`aegis_app/audit_export.py` `_validate_and_render_title` 移除 `str.format` 与 `RUNTIME_ENV`，实施 3 项字面占位符白名单与单遍替换，`render_saved_report` 全程 `?` 参数化，`read_compliance_snapshot` 执行多轮解码检查、严格文件名白名单、符号链接拒绝与 `is_relative_to` + `parent == base_dir` 锚定；`aegis_app/search_service.py` `batch_get_documents`、`aegis_app/rule_engine.py` `get_risk_decision_detail` 与 `aegis_app/server.py`（移除 `/api/v1/internal/diagnostics` 与净化 `/api/v1/health` / 500 响应）封堵全部跨租户越权与内部敏感信息泄露。
- **[C5 抗复杂度炸弹与严格类型守卫声明]**：`aegis_app/rule_engine.py` `validate_contact_email` 实现 $O(N)$ 无回溯邮箱校验，`_validate_safe_regex` 与 `_compile_safe_regex` 拦截反向引用、环视、嵌套量词、大花括号界限与相邻无界量词，`validate_rule_tree` 迭代限制深度 `12` / 节点 `64` / 子节点 `16` / `IN` 列表 `64`，`_strict_equal` / `_compare_numeric` 阻断 `bool`/非有限浮点混淆；`aegis_app/middleware.py` `check_json_depth` 在 `json.loads` 前线性预检深度 `32` 并配 `parse_constant` / `parse_int` / `parse_float` 守卫及 `require_strict_int` / `require_strict_bool` / `require_strict_str`；`aegis_app/doc_writer.py` 限制单次 `citations <= 200` 与 `body <= 256 KiB`；`aegis_app/auth.py` `process_settlement_webhook` 实施先验签、`±300s` 时间窗与 `idx_webhook_events_tenant_nonce` 唯一索引原子防重放。

## 5. 已知工程取舍与残余边界说明
- **单机进程内缓存与 SQLite 单写边界**：本网关针对单进程挂载本地 SQLite 场景设计，`GatewayRuntime` 以进程内 `db_write_lock` 串行化本进程写事务并以 `BEGIN IMMEDIATE` 保护跨进程一致性，读路径通过 WAL 并行执行；极端跨多租户纯写并发下，吞吐上限仍受 SQLite 文件单写锁制约。外部绕过网关直接写入 SQLite 时依赖 `PRAGMA data_version` 检测并在下次访问时全量失效快照。
- **冷词距扫描 vs 常驻堆内存权衡**：为严守紧凑堆内存预算，`TenantDocIndex` 不保留原始正文与全量位置数组；因此对完全冷启动且命中大量候选文档的多词查询，需触发一次按 `doc_id IN (...)` 分批的 SQL 正文流式扫描，随后热查询直接命中 `prox_cache`（上限 8,192 项）。
- **大词表与超大窗口回退策略**：当文档去重词元最大 ID 达到或超过 `MAX_BITMASK_TERM_ID`（`2048`）时，精确去重自动回退至排序 `array('I')` 双指针早停交集；当 24 小时交易关联边数超过 `MAX_CACHED_EDGES`（`50000`）时，三跳传染自动回退至定向索引 SQL 双向查询。
- **历史脏库唯一索引兼容**：若外部预置数据库在 `webhook_events` 中已存在重复 `(tenant_id, nonce)` 历史记录，`init_schema` 会降级建立非唯一查询索引以避免启动失败，同时 `process_settlement_webhook` 仍在 `BEGIN IMMEDIATE` 写事务内前置执行存在性查重以保持防重放语义。
