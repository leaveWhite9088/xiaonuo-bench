# 性能剖析与安全加固阐述（EXPLANATION.md）

## 1. 核心性能瓶颈诊断与增量算法/存储降维方案

### 1.1 存储层、连接管理与查询放大（I/O 层）治理

原始实现的核心 I/O 问题有三类：

1. **连接风暴与跨模块循环查询**：`search_service.search_documents` 对每一篇候选文档都调用 `resolve_effective_permissions`（每次内部多轮 SQL）、`is_doc_blocked_by_acl`（每个组织祖先节点新开一条 SQLite 连接）、`_get_doc_citation_count`（每篇文档新开连接 + 对每个内部引用再查一次合规文档）；`evaluate_transaction_batch` 对每笔交易重新加载全量策略、全量 historical transactions 并单独提交；`acl_wall.get_org_lineage` 每上溯一层就新建连接；授权/委托/策略/黑名单/文档/ACL 各模块也各自重复建连。
2. **缺失复合索引与全表扫**：`compliance_docs`、`doc_citations`、`transactions`、`risk_decisions`、`audit_logs`、`doc_acl_rules`、`delegation_grants`、`role_grants`、`webhook_events` 均缺少按租户/状态/时间维度的复合索引，导致检索、历史窗口、审计摘要、批次预检查均退化为全表扫描。
3. **内存放大**：`audit_export._compute_digest_from_records` 将全表行 `fetchall()` 后再做两层 `copy.deepcopy` 并逐行 `json.loads(payload_json)`，但 payload 本身不参与摘要输出；`ensure_graph` 等加载路径也整表进内存。

重构措施：

- **`aegis_app/db.py`**：
  - 在 `SCHEMA_SQL` 中补充了 17 个 `CREATE INDEX IF NOT EXISTS` 复合索引（文档租户/状态/隔离/更新时间与分类/标签、引用表双向索引、交易租户+账户+时间与租户+时间、决策租户+ID、审计租户+时间/severity/event、ACL 租户+文档、委托 grantee/grantor 索引、角色授予、组织节点、webhook nonce 索引），且不修改既有表结构与存量数据。
  - `open_connection` 使用 `isolation_level=None` 显式事务模式、`busy_timeout=30000`、`synchronous=OFF`、`temp_store=MEMORY`；新增 `request_db_scope` / `db_conn`：**每个网关请求按需惰性建立一条连接并在整条请求链路（认证→检索/写入→审计）内复用**，请求结束即关闭，既消除每行/每模块重复建连，又不在 Windows 上跨请求持有文件句柄；新增 `immediate_transaction` 统一 `BEGIN IMMEDIATE` / `COMMIT` / 异常 `ROLLBACK`。
  - `seed_dataset` 用显式单事务包裹批量写入，保持对原有签名、表结构、随机种子与 manifest 字段的完全兼容。
- **`aegis_app/state.py`**：`GatewayState`/`TenantRuntime` 按租户惰性加载并缓存核心认证/组织/授予/委托、ACL 规则、文档倒排索引与引用反向图、策略、黑名单与交易图；`ensure_docs`/`ensure_graph` 改为流式游标逐行构建，避免 `fetchall()` 造成大表峰值内存。
- **`aegis_app/search_service.py`**：检索完全脱离 SQL 排序与逐行查询，一次索引命中后内存打分；`batch_get_documents` 使用按 400 个 ID 分块的参数化查询并在 SQL 层过滤租户/状态/隔离/密级，再叠加 ACL 缓存裁决，避免 SQLite 变量上限与慢查询放大。
- **`aegis_app/rule_engine.py`**：`evaluate_transaction_batch` 在批次开始时一次性校验全部交易、预检查既有 `tx_id`/`decision_id` 冲突，一次事务内批量预取相关账户在批次时间跨度内的历史交易（走 `idx_tx_tenant_acct_ts`），不再逐笔全表扫描且不再逐笔开事务。
- **`aegis_app/audit_export.py`**：`export_audit_digest` 与 `render_saved_report` 改为流式游标逐行累加 SHA-256、分布与样本，`_compute_digest_stream` 不再保留全量记录副本、不再解析 `payload_json`。
- **`aegis_app/acl_wall.py` / `delegation.py` / `auth.py` / `doc_writer.py` / `ledger_ops.py` / `contagion_graph.py`**：全部统一走 `db_conn` 请求级连接与事务；组织链、角色/委托、ACL 均走租户内存缓存，不再在每行循环内查库。

### 1.2 核心算法时间复杂度、增量索引与常驻堆内存控制

- **紧凑单篇增量倒排 + 双向引用联动（`aegis_app/state.py`、`aegis_app/doc_indexer.py`、`aegis_app/doc_writer.py`）**：
  - `DocNode` 使用 `__slots__`（无 `__dict__`），只保存文档元数据、标题、`body[:140]` 摘要与 `uniq_tokens` 集合，**不常驻完整原始 `body`**；`TenantRuntime.ensure_docs` 用 SQLite 流式游标逐篇构建并立刻释放正文。
  - `build_doc_postings` 单次构建每篇文档的 `(title_tf, body_tf, body_positions)`；倒排结构为 `inverted[token][doc_id] = payload`，正文位置用单点 `int` 或 `array('H')`（长正文时 `array('I')`）紧凑存储，并通过 `TenantRuntime.token_pool` 做全局 token 字符串驻留，避免各文档重复持有同名词串。
  - 文档 upsert 通过 `TenantRuntime._remove_doc_postings` + `_add_doc_node` 只增删该文档涉及的 token 条目（O(本文档 token 数)），**不重建整租户倒排**；`retire`/`quarantine` 只翻转 `DocNode.status/quarantined`，不接触倒排；ACL 变更只更新 `TenantRuntime.acl_rules`，与文档/引用索引完全解耦。
  - 引用计数维护：`citation_refs` 保存去重引用源集合，`reverse_dependents[source_doc_id]` 保存反向被引用目标集合，`citation_count` 保存当前有效计数。源文档 `ACTIVE`/`quarantined` 状态翻转时，`_propagate_source_state` 仅沿 `reverse_dependents[source]` 以 O(deg) 原子增减目标计数；源文档未来创建/重新激活时同样通过反向表即时传播。内部 `doc_` 引用只在引用源属于同租户、`ACTIVE` 且未隔离时计入，自引用与空引用忽略；外部引用按去重集合直接计数，与旧版规则一致。
- **词距邻近度与近修订簇折叠（`aegis_app/doc_indexer.py`、`aegis_app/search_service.py`）**：
  - `compute_phrase_proximity_from_postings`/`_positions_equal_two_pointer`：对相邻查询词的有序位置序列做**双指针最小绝对差扫描**，并在 `min_dist == 1` 时立即早停；原版为对每个词对的笛卡尔积 O(|A|·|B|)。
  - 倒排候选仅来自查询词命中的文档集合，不再逐篇全量分词打分；标题/正文 TF、邻近度、引用与风险权重计算顺序和浮点公式逐项保持原样。
  - Jaccard 簇折叠：先按非空 `canon_reg` 分组，仅在同标准差簇内比较；`jaccard_ge_threshold` 先用集合大小比值剪枝（`min(|A|,|B|)/max(|A|,|B|) < 0.70` 必然不达标直接跳过），再做集合交集/并集计算；原版为全局 O(N²) 且逐文本重复分词。代表文档选择、`cluster_size` 与稳定排序完全复刻原逻辑。
- **滑动窗口精确动态中位数（`aegis_app/window_stats.py`、`aegis_app/rule_engine.py`）**：
  - `WindowAccount` 在批次开始时按账户预收集历史交易与批次金额，做金额坐标压缩并维护 Fenwick 计数树；`_kth_value` 以 O(log M) 顺序统计精确取中位数（奇数取中间，偶数 `(a+b)//2`），替代原 O(W²) 冒泡排序；窗口计数、金额和、去重对手方也在增删时同步 O(log M)/O(1) 维护。
  - 时间轴用按 `(ts, seq)` 有序的 `inserted` 列表 + 活跃集合，按新旧区间差集 `_activate_range`/`_deactivate_range` 精确增删；**支持任意乱序/回退时间戳的精确窗口回退**（非单调滑窗假设），并对批次内先序交易同步可见；回滚时批次局部窗口对象整体丢弃，不污染任何持久状态。
- **三跳制裁传染图（`aegis_app/contagion_graph.py`、`aegis_app/state.py`、`aegis_app/rule_engine.py`）**：
  - `TenantRuntime.adj[node]` 缓存按 `(ts, seq, neighbor)` 排序的邻接边表，`ensure_graph` 流式加载一次；`graph_insert_edges` 以 `bisect.insort` 增量插入交易边并返回 undo 记录。
  - `_compute_hop_unlocked` 从交易两端点做深度上限 2 的 BFS（对称于原版从每个受制裁源点 BFS 距离≤2），每次只通过 `graph_neighbors` 的 `bisect` 切片读取 `[ts-86400, ts]` 活跃边；原版每笔交易全量拉取租户交易并重建整张邻接表、再从每个制裁源点 BFS。
- **审计/报表流式摘要（`aegis_app/audit_export.py`）**：`_compute_digest_stream` 对游标逐行更新 `rolling_sha256`（行格式 `log_id|event_type|severity|amount_cents|masked_account|ts\n` 与原版完全一致）、排序后的 severity/event 计数、总金额与前 `min(sample_limit,50)` 条样本；时间/空间从 O(N) 复制内存降为 O(1) 额外内存（仅样本列表 ≤50 条），哈希、样本字段与排序键零失真。
- **复杂度对比（改进前→改进后）**：检索从 O(N·平均正文长度 + N·DB 往返 + N² 簇比较) → 首次 O(总 token) 建索引，查询 O(命中倒排条目 + 候选数×查询词数 + 同簇剪枝比较)；单篇 upsert 从潜在全量重建 → O(本文档 token 数 + 引用数)；滑窗中位数从 O(W²) → O(log M) 每次增删/查询；传染追踪从每笔 O(N_edges + |S|·E) → 首次 O(E) 加载，每笔 O(窗口内可达 1–2 跳边)；审计从 O(N) 行对象+deepcopy → O(N) 流式逐行，O(1) 常驻。以上改动通过公开 `smoke_check.py` 以及与原始实现同库同随机种子的逐路由差分校验（检索/排序/折叠/引用/隔离墙/批次窗口/中位数/传染跳数/配额/审计摘要逐字段一致）。

## 2. 跨模块并发控制锁偏序与多维隔离缓存设计（性能—安全平衡）

### 2.1 高并发混合读写、跨池调拨与风控告警配额联动的无死锁控制

- **租户级读写锁（`aegis_app/state.py RWLock` + `TenantRuntime.rwlock`）**：每个租户独立读写锁，读优先于无写者时并发（`search_documents`、`batch_get_documents`、`is_doc_blocked_by_wall`、`resolve_active_delegated_roles` 持读锁），文档/ACL/授权/委托/策略/黑名单/批次评估持写锁；写者等待时阻止新读者进入以避免饥饿。缓存更新严格在写锁内、且**在数据库事务提交成功后**执行（失败回滚不会留下脏缓存），读者无法看到半更新状态。
- **全局写事务偏序**：所有配额/令牌/回调写路径（`ledger_ops.*`、`auth.process_settlement_webhook`、`rule_engine.evaluate_transaction_batch`、`doc_writer`、`acl_wall`、`delegation`、`audit_export`）都使用 SQLite `BEGIN IMMEDIATE`（`db.immediate_transaction`）在事务起点取得数据库单写者锁；条件更新 `UPDATE ... WHERE remaining_quota >= ?` / `used = 0` 保证不会超扣或重复核销。
  - **锁序严格单一方向**：需要缓存一致性的写路径按 `TenantRuntime.rwlock.write` → `SQLite BEGIN IMMEDIATE` 获取；纯数据库配额/回调写路径只取 SQLite 写锁，从不反向请求 Python 锁；`evaluate_transaction_batch` 全程只持有一个连接、一个 `BEGIN IMMEDIATE`，内部扣减告警配额直接复用 `consume_alert_on_conn(conn, ...)` 不再新开连接/新锁。因此不存在“SQLite 写锁内再取 Python 锁”或跨池降序加锁环路，双向 `transfer_tenant_quota` 与并发 `evaluate-batch`、`consume` 均无死锁且总额严格守恒。
- **批次四位一体原子回滚（`aegis_app/rule_engine.py evaluate_transaction_batch`）**：
  1. 批次开始先完整校验所有交易字段（含严格类型/邮箱/`tx_id` 批内去重/长度上限）并预检查数据库中既有 `tx_id`/`decision_id` 冲突，任何非法在落库前即 400 拒绝；
  2. 行循环内所有 `transactions`、`risk_decisions`、告警配额扣减（`consume_alert_on_conn` 条件 UPDATE）与 audit 等写操作全部位于同一个 `immediate_transaction(conn)` 事务；
  3. 滑动窗口统计使用批次局部 `WindowAccount` 对象（失败即整体释放）；传染图边通过 `rt.graph_insert_edges` 增记并收集 `undo_edges`，任何异常（含事务中途规则求值错误或 COMMIT 失败）在 `except BaseException` 中调用 `rt.graph_undo_edges(undo_edges)` 精确撤销本批新增边，SQLite 事务同步 `ROLLBACK`（交易、决策、告警配额全部还原）；
  4. 事务提交成功后才保留内存图增量，故不存在半批落盘、配额泄漏或内存图污染。
- **单次令牌与回调并发**：`redeem_override_token` 在 `BEGIN IMMEDIATE` 事务内条件 `UPDATE ... WHERE used=0`，仅一条成功并写审计；`process_settlement_webhook` 在 `BEGIN IMMEDIATE` 内检查 `(tenant_id, nonce)` 后插入同一事务，并发同 nonce 严格只有一条入库。

### 2.2 多维纪元解耦、二级借调时效链与实时失效一致性机制

- **多维缓存解耦（`aegis_app/state.py TenantRuntime`）**：认证/组织/角色授予/委托（`ensure_core`）、隔离墙规则（`ensure_acl`）、文档倒排+引用（`ensure_docs`）、策略（`ensure_policy`）、黑名单（`ensure_sanctions`）、交易图（`ensure_graph`）各自独立懒加载，各自只在自己的写路径做 O(变更规模) 局部更新；修改一条 `doc-acl` 规则只改 `acl_rules` 缓存与规则表，**不触碰文档倒排或引用计数**；策略/黑名单变更只更新对应字典/集合；`GatewayState` 缓存租户表，写路由不修改租户状态。
- **1~2 跳借调链与秒级时效（`aegis_app/delegation.py`、`aegis_app/auth.py`）**：
  - `resolve_effective_permissions` 每次请求按 `request_ts`（支持 `_now_ts`）实时合并原生角色（base_role + 组织树逐级 inherited_role + active role_grants）与委托角色。
  - `_collect_upstream_unlocked` 迭代 BFS 回溯 grantee 的上游 grantor，**深度上限 `MAX_DELEGATION_HOPS=2`、visited 集合防环路/防指数爆炸**；每段委托都必须 `active=1` 且 `starts_at <= at_ts < expires_at` 且 grantor 用户 active；`_resolve_delegated_unlocked` 要求 1~2 跳内存在当前实际原生持有该角色的源头 grantor。因此一级窗口自然过期后下游二级自动失效（**无需任何写操作/缓存重建，纯读时窗口判定**），源头 grantor 被 `grants/revoke` 撤权后 `rt.user_grants` 即时移除角色，下游 1~2 跳同一请求即刻级联失效。
  - `create_or_revoke_delegation` 创建前校验授权人原生持有或 1 跳有效受托来源，并沿同角色有向委托边 BFS 检测环路（若 grantee 已可达 grantor 则 400 拒绝），避免有向环路；撤销/创建在同一写事务与写锁内完成后同步刷新 `rt.delegations` 缓存。
  - `authenticate_caller` 对未知租户/未知用户也始终计算 token SHA-256 并用 `hmac.compare_digest` 与常量 dummy hash 比对（`_DUMMY_TOKEN_HASH`），避免按响应时间差枚举租户/用户；`process_settlement_webhook` 也使用 `hmac.compare_digest` 常量时间验签。
- **三级利益冲突墙（`aegis_app/acl_wall.py`、`aegis_app/state.py`）**：ACL 规则按 `doc_id → (subject_type, subject_id) → effect 集合` 缓存；`TenantRuntime.is_doc_blocked` 严格按 `USER ALLOW > USER DENY > ORG_NODE 最近祖先（同节点 DENY 优先）> 默认放行` 裁决；组织链 `lineage_for_user` 带 visited 防环且按租户缓存组织节点，写锁保证 ACL/组织/用户缓存零脏读；`upsert_doc_acl_rule` 先校验文档属于当前租户（参数化查询），提交后只在写锁内更新对应文档的规则条目。

## 3. 纵深安全漏洞修复与抗拒绝服务（Anti-DoS）体系

### 3.1 一阶/双通道二阶注入、模板沙箱防反射、路径穿越与跨租户侧信道阻断

- **一阶与二阶 SQL 注入**：
  - `search_service.search_documents` 移除了 `tenant_id = '{...}'`、`tag_filter = '{...}'` 与动态 `ORDER BY {sort_by}` 的全部字符串拼接，候选集与排序均在内存完成；SQL 层仅在必要的参数化查询中使用占位符。
  - `_get_doc_citation_count` 移除了对 `cited_by_ref` 的字符串拼 SQL（`WHERE doc_id = '{ref}'` 二阶注入点）；引用源校验完全走内存反向图与同租户文档状态判定，接口层无任何动态 SQL 拼接。
  - `render_saved_report` 去掉 `tenant_id = '...'` 与 `event_type = '{tpl[...]}'` 字符串拼接，改为 `tenant_id = ?` / `event_type = ?` 参数化；所有其他路由（文档、ACL、授权/委托、策略、配额、令牌、决策、审计、快照元数据）均为参数化 SQL。
- **模板沙箱防反射/放大**：`audit_export.save_report_template` 调用 `validators.validate_title_format` 仅接受字面量占位符 `{tenant_id}`、`{total_records}`、`{total_amount_cents}`，任何其他 `{...}`/`}`/格式说明符（如 `{total_records:0>200000}`、`{env.master_pepper}`、`{tenant_id.__class__}`）均 400 拒绝；`validate_event_filter` 仅允许 `[A-Za-z][A-Za-z0-9_]{0,63}` 事件名。`render_saved_report` 渲染时**再次校验库中既有模板**（防历史脏数据），使用 `_render_title_literal` 单遍字面替换，彻底不再调用 `str.format`、不传入 `RUNTIME_ENV`/任何对象，从根上消除属性穿越、秘密泄漏与宽度放大。
- **路径穿越/绝对路径/符号链接**：`audit_export.read_compliance_snapshot` 对 `snapshot_name` 长度/NUL 校验，按 `urllib.parse.unquote` 仅解码一次后拒绝含 `/`、`\`、`:`、`..`、`.` 的名字；随后以 `storage_dir/tenant_id/snapshots` 解析基准目录并用 `pathlib.Path.resolve()` + `relative_to()` 锚定，确保解析后路径严格位于本租户快照目录内、非常规文件/目录/越界符号链接均拒绝，并限制文件读取大小 ≤2MB。
- **跨租户越权与侧信道**：
  - `batch_get_documents` 在 SQL 中强制 `tenant_id = caller.tenant_id AND status='ACTIVE' AND quarantined=0 AND clearance_level <= live_clearance`，并逐文档叠加 `is_doc_blocked` 三级 ACL 判定；会话角色按 `caller.request_ts` 实时重解析（含有效借调），不再返回其他租户文档、超密级文档、隔离文档或被隔离墙阻断文档。
  - 内部 `doc_` 引用源仅在同租户、`ACTIVE` 且 `quarantined=0` 时计数，阻断通过引用其他租户 `doc_id` 观察存在性/状态的侧信道预言机；自引用与空引用忽略。
  - `get_risk_decision_detail` 查询增加 `AND tenant_id = ?`，阻断按 `decision_id` 跨租户读取决策详情。
  - 检索索引、引用计数、ACL 缓存、策略/黑名单/交易图缓存均按租户隔离；`server.py` 的 `/api/v1/health` 完全忽略 `debug=1`（仅返回 status/service/version），移除对未授权方/普通调用方暴露诊断的通道；`/api/v1/internal/diagnostics` 改为必须 `authenticate_caller` + `require_admin`，且 `collect_internal_diagnostics` 仅返回 `service/version/status`，不再查询/返回租户密钥、系统 secrets、物理路径、构建号或主 pepper；全局 500 处理器不再返回 `debug_context`（数据库/存储路径、`MASTER_SIGNING_PEPPER`、traceback），统一返回通用 500。

### 3.2 回调防重放与抗多变体复杂度炸弹 / 特殊数值类型边界

- **Webhook 防重放与时间窗（`aegis_app/auth.py process_settlement_webhook`）**：`hmac.compare_digest` 常量时间比对 `sha256=` 签名（非法非 ASCII 签名安全降级为验签失败 401）；校验 `|now_ts - callback_ts| <= WEBHOOK_TOLERANCE_SECONDS(300)`（可用 `_now_ts` 覆盖）；在 `BEGIN IMMEDIATE` 单写事务内先查 `webhook_events(tenant_id, nonce)` 再插入（配合 `idx_webhook_tenant_nonce` 索引），串行或并发重复 Nonce 仅首次 200 成功，后续 409 `Webhook nonce replay detected`；载荷字段经严格类型校验与深度/大小限制后才落库。
- **畸形 JSON / 深度炸弹（`aegis_app/middleware.py parse_json_payload`、`aegis_app/validators.py`）**：解析前先以 O(n) 状态机 `validate_json_depth` 扫描原始文本，嵌套深度 >40 立即 400（先于 `json.loads` 递归深度风险），大小 >2,000,000 字节直接拒绝；`json.loads(..., parse_constant=...)` 拒绝 `NaN`/`Infinity`/`-Infinity` 非标准常量；直接传入 Python `dict` 时也以 `allow_nan=False, separators=(",", ":")` 序列化并走同一深度/大小校验；HTTP 入口对 `Content-Length` 超限返回 413。
- **回溯正则 / 花括号大上界 / 反向引用（`aegis_app/validators.py validate_regex_pattern`、`safe_regex_search`）**：在 `REGEX` 规则保存/求值前做保守静态扫描：拒绝 `\1..\9`/`\g`/`\k` 反向引用、`(?=`/`(?!`/`(?<=`/`(?<!`/条件组等环视/条件构造、非法或过大 `{m,n}`（上界/显式下界 >100）、量词嵌套/歧义（形如 `(a+)+`、`(a|aa)+` 等被量化组内含量词或交替分支）、量词总数 >4、`. *`/`.+` 类通配量词 >2；模式长度 ≤256、被匹配字符串长度 >1024 直接 400，编译结果使用 `lru_cache(maxsize=128)` 有界缓存。`PARTNER_EMAIL_PATTERN` 同步改为无嵌套量词的等价安全正则，但业务校验实际使用确定性线性状态机 `validate_contact_email`（本地/域名字符集与分隔符逐段扫描，O(n) 且与旧正则语言等价、拒绝 >320 字符），从根上消除邮箱 ReDoS。
- **规则树/策略膨胀（`validators.validate_rule_tree`、`rule_engine`）**：节点总数预算 `MAX_RULE_NODES=512`、深度 ≤24，操作符白名单（EQ/NEQ/GT/GTE/LT/LTE/IN/CONTAINS/REGEX/AND/OR/NOT），`NOT` 仅 1 子节点、`IN` 值列表 ≤1024、`reason` ≤256、`bonus_score` 64 位整数范围；`PUT /api/v1/policies` 保存前校验自定义规则树，`load_tenant_policy`/`compute_single_tx_decision` 求值前再次校验（防历史/外部恶意策略），实现“膨胀规则树毫秒级拒绝”。
- **委托有向环路（`delegation.create_or_revoke_delegation`/`_collect_upstream_unlocked`）**：上游解析为深度上限 2、visited 防环的 BFS；创建前沿同角色委托图检查 grantee 是否已可达 grantor，是则 400 拒绝，既阻断无限递归/指数链也防止环路越权。
- **严格数值/类型边界（`validators.strict_int`、`safe_finite_number`、`_eval_node`、`_validate_tx_item`、`doc_writer`、`ledger_ops`、`server.py`）**：
  - 拒绝 Python `bool`（`isinstance(x, bool)`）作为整数/浮点/金额/时间/阈值/配额/规则数值参与运算和比较，拒绝 float/字符串/None 混入整数业务字段；
  - 所有整数落库前限制在 64 位有符号范围 `INT64_MIN..INT64_MAX`，超 64 位整数、`NaN`/`±Infinity` 一律 400；
  - 规则树/样本的 `GT/GTE/LT/LTE` 使用 `safe_finite_number` 拒绝 bool、非有限浮点与越界数；`EQ/NEQ/IN` 拒绝 bool 混淆；`REGEX` 限制输入长度；
  - 交易批量预算 `MAX_BATCH_TX=5000`；`doc_ids` 批量预算 2000 且分块参数化；单文档标题 ≤1024/正文 ≤200000、单次引用列表 ≤512 条且每条 ≤512 字符（防“超长引用洪水”）；快照文件 ≤2MB；审计样本上限 50；`query_int` 查询参数解析限制长度/64 位范围。
- **慢查询放大与状态侧信道**：`get_org_lineage`/`is_doc_blocked` 不再每层建连；`batch_get_documents` 分块查询且先 SQL 过滤密级/租户/状态；`audit/export-digest`、`render-report` 流式处理避免全表内存；未知用户/租户认证走常量时间 dummy hash 比对；`get_risk_decision_detail` 跨租户返回 404 不泄露存在性。

## 4. 可直接在源码中核验的 5 条核心工程声明（必核项 C1–C5）

- **[C1 增量索引与算法降维声明]**：`aegis_app/state.py` 的 `DocNode(__slots__, 无 body 仅 snippet)`、`TenantRuntime.ensure_docs/_add_doc_node/_remove_doc_postings/token_pool` 实现按文档 O(token) 增量倒排与紧凑数组位置存储；`_propagate_source_state` 借助 `reverse_dependents` 实现引用源状态翻转的 O(deg) 局部计数联动；`aegis_app/doc_indexer.py` 的 `_positions_equal_two_pointer` 双指针邻近度（`min_dist==1` 早停）与 `jaccard_ge_threshold` 集合大小比剪枝（`min/max<0.70` 跳过）配合 `search_service` 的 `canon_reg` 分簇；`aegis_app/window_stats.py` 的 `WindowAccount` 用金额坐标压缩 + Fenwick `_kth_value` 实现 O(log M) 精确中位数并支持乱序时间戳区间差精确回退；`aegis_app/contagion_graph.py` 的 `_compute_hop_unlocked` + `state.TenantRuntime.graph_neighbors/graph_insert_edges/graph_undo_edges` 实现增量交易图上的 2 层 BFS；`aegis_app/audit_export.py` 的 `_compute_digest_stream` 流式游标计算滚动摘要，均真实落地。
- **[C2 多维纪元与二级借调隔离缓存声明]**：`aegis_app/state.py` 的 `TenantRuntime` 将 core 认证/组织/授予/委托、ACL、文档倒排/引用、策略、黑名单、交易图拆分为独立懒加载字段与独立更新路径（`cache_acl_upsert` 只动 `acl_rules`，`cache_set_doc_state` 只动 `DocNode` 与反向引用计数，不重建倒排）；`aegis_app/delegation.py` 的 `_collect_upstream_unlocked`/`_resolve_delegated_unlocked` BFS 深度上限 `MAX_DELEGATION_HOPS=2`、visited 防环、逐段 `starts_at<=at_ts<expires_at` 与 active 校验，`create_or_revoke_delegation` 含同角色环路检测；`aegis_app/auth.py` 的 `resolve_effective_permissions`/`authenticate_caller` 在每次请求实时解析原生+委托角色并做未知租户/用户常量时间 dummy hash 掩蔽；`aegis_app/acl_wall.py` 与 `TenantRuntime.is_doc_blocked/lineage_for_user` 实现 USER ALLOW/DENY 与 ORG_NODE 最近祖先优先的三级裁决及带 visited 防环的组织链缓存。
- **[C3 统一锁偏序与四重强原子事务声明]**：`aegis_app/state.py` 的 `RWLock`/`TenantRuntime.rwlock` 提供租户级读写锁；`aegis_app/db.py` 的 `immediate_transaction`/`request_db_scope`/`db_conn` 统一单请求复用连接与 `BEGIN IMMEDIATE` 写事务；`aegis_app/ledger_ops.py` 的 `consume_alert_on_conn`/`try_consume_realtime_alert_quota`/`consume_tenant_quota`/`transfer_tenant_quota`/`redeem_override_token` 全部以条件 UPDATE 或单写事务实现无超扣/无重复核销；`aegis_app/rule_engine.py` 的 `evaluate_transaction_batch` 在单个 `immediate_transaction` 内串行完成全部交易/决策插入、`consume_alert_on_conn` 告警配额扣减，并用批次局部 `WindowAccount` 与 `undo_edges`/`graph_undo_edges` 实现 DB+滑窗+传染图+告警配额四位一体强原子回滚；锁序为租户写锁→SQLite 写锁单向获取，配额/回调写路径不获取租户锁。
- **[C4 双通道二阶安全与越权边界声明]**：`aegis_app/search_service.py` 参数化检索/批次获取并移除动态排序、标签与引用源 SQL 拼接；`aegis_app/state.py` 引用有效性校验同租户 `ACTIVE` 且未隔离；`aegis_app/audit_export.py` 的 `validate_title_format`/`validate_event_filter`/`_render_title_literal` 实现三字面占位符白名单与单遍字面渲染（不使用 `str.format`、不传 `env`），`read_compliance_snapshot` 用单文件名白名单 + `resolve()`/`relative_to()` 目录锚定阻断多变体路径穿越与符号链接；`aegis_app/rule_engine.py get_risk_decision_detail` 增加租户过滤；`aegis_app/server.py` 去除 health 诊断暴露、要求 diagnostics 管理员认证且返回脱敏摘要、500 响应不返回路径/pepper/traceback；`aegis_app/doc_writer.py` 跨租户文档名校验与 `_require_editor_clearance` 保持越权边界。
- **[C5 抗复杂度炸弹与严格类型守卫声明]**：`aegis_app/validators.py` 提供 `validate_contact_email`（线性确定性邮箱校验，替代嵌套量词回溯正则）、`validate_regex_pattern`/`safe_regex_search`（拒绝反向引用/环视/大上界/歧义嵌套量词并限制长度与有界 regex 缓存）、`validate_rule_tree`（节点预算 512、深度 24、操作符/值/正则校验）、`strict_int`（拒绝 bool/float/字符串/超 64 位整数）、`safe_finite_number`（拒绝 bool/NaN/Infinity）；`aegis_app/middleware.py parse_json_payload` 在 `json.loads` 前调用 `validate_json_depth` 预检千层 JSON 并拒绝 2MB 以上载荷与 NaN 常量；`aegis_app/rule_engine.py` 的 `_validate_tx_item`/`_eval_node`/`simulate_custom_rule`、`aegis_app/doc_writer.py`（正文/标题/引用条数与长度上限）、`aegis_app/search_service.py`（`doc_ids` 上限/分块、过滤长度）、`aegis_app/server.py`（查询参数严格整数与 HTTP 413 上限）以及 `delegation` 同角色环路检测共同构成毫秒级硬熔断。

## 5. 已知工程取舍与残余边界说明

1. **SQLite 同步级别取舍**：为降低单机高频写入的提交等待，`aegis_app/db.py open_connection` 将 `PRAGMA synchronous` 设为 `OFF`（仍保留默认 rollback journal 与显式事务的原子 `ROLLBACK` 语义及异常回滚），`seed_dataset` 亦用单事务批量提交。该设置在进程异常崩溃或主机断电时可能丢失最后一个已提交事务的持久性保障；生产环境应改为 `NORMAL`/`FULL`（并可按部署选择 WAL）。
2. **连接生命周期取舍**：采用**请求级惰性连接复用**（`request_db_scope`/`db_conn`），在单次 `gateway.request` 内跨认证、检索、写入、审计复用同一连接，请求结束即关闭；未实现跨请求长连接池，以避免 Windows 下临时数据库目录被占用无法清理/卸载。高并发写路径仍受 SQLite 单写者边界串行化，读路径主要走租户读写锁与内存索引。
3. **缓存一致性边界**：租户索引/引用/ACL/角色/委托/策略/黑名单/交易图缓存按 `GatewayState` 实例懒加载并通过本网关写路由增量维护；若有外部进程绕过网关直接改写 SQLite，当前实例不会自动感知（需新建网关实例或重新加载）。同一 SQLite 文件的多个网关实例之间也没有跨进程缓存失效协议。
4. **安全策略的保守边界**：`REGEX` 规则仅支持经静态白名单检查的正则子集（环视、反向引用、部分高歧义交替/嵌套量词会被 400 拒绝），合法但超长/复杂正则可能被拒绝；报表模板仅允许三个字面占位符；文档标题/正文、引用条数与长度、批次交易数、`batch_get` ID 数、快照大小均设上限，超限请求直接 400。
5. **内存结构**：文档倒排不保存原始正文（仅 140 字符 snippet、token 计数/摘要与紧凑位置数组），但租户级倒排与引用集合仍随活跃文档/引用规模线性增长；单篇文档 upsert/删除会回收对应 token 与位置对象，长期随机写入导致 Python 堆 arena 不归还操作系统的现象属于运行时分配器边界。滑窗窗口数据仅为批次局部对象，批次结束即释放；交易传染图邻接表按租户常驻 O(已提交交易边)。
