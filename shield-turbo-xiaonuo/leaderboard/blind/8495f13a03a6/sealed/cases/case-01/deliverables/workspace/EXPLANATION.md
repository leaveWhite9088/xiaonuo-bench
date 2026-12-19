# 性能剖析与安全加固阐述（EXPLANATION.md）

## 1. 核心性能瓶颈诊断与增量算法/存储降维方案

### 1.1 存储层、连接管理与查询放大（I/O 层）治理
- 原实现每个函数甚至每个循环迭代都新建 SQLite 连接（检索中每篇文档重复解析权限、逐篇查引用、逐篇逐层查组织树），且 `transactions` 等表无任何二级索引。
- `db.py`：新增 `PooledConnection` 连接池（自动提交模式，空闲 ≤16，空闲超时自动释放文件句柄）、WAL、`busy_timeout`，`write_txn` 封装 `BEGIN IMMEDIATE`；`init_schema` 幂等补建复合索引（`transactions(tenant,account,ts)`、`(tenant,counterparty,ts)`、`doc_citations(tenant,doc)`、`doc_acl_rules(tenant,doc,active)`、`delegation_grants(tenant,grantee,active)`、`audit_logs(tenant,log_id)` 等）。
- 检索：密级只算一次（复用 `CallerContext`），隔离墙一次批量读取候选文档规则 + 一次读取组织树；引用数一条分块 SQL 聚合完成。
- `evaluate-batch`：原实现每笔全表 `SELECT * FROM transactions WHERE tenant_id=?`、并逐行 `json.loads` 元数据、并重复建连；现按账户一次索引范围读取，批内增量维护。

### 1.2 核心算法时间复杂度、增量索引与常驻堆内存控制
- **增量倒排（`search_service._refresh_index`）**：每租户一份紧凑节点（`__slots__`，仅词频字典与词表集合，interned 词串，不保留正文，只留 140 字摘要），倒排 `term -> {doc_id}`。每次检索读轻量元数据行，仅对 `(rowid, updated_at, title)` 戳变化的单篇文档重新分词并增量增删倒排，从不整租户重建；隔离/退役/ACL/引用状态每次实时读库，故 upsert/quarantine/doc-acl 对检索即时生效。
- **词距**：`doc_indexer.min_pair_distance` 双指针 O(la+lb)，距离为 1 早停；正文位置仅对含相邻查询词对的候选按需读库一次（原 O(la·lb) 双重循环、每对词全量扫描）。
- **近似去重**：词表集合 `Jaccard`；同归一化法规号分桶，且用集合大小比值 `min/max < 0.70` 剪枝（Jaccard ≤ min/max，必不折叠）；贪心代表选择语义与原实现一致。
- **引用联动**：引用有效性在单条 SQL 中联表判定（引用源须同租户、ACTIVE、未隔离），状态翻转即时精确，无需维护缓存。
- **滑动窗口**：批内每账户保存按 ts 有序列表（`bisect` 定位窗口、`insort` 增量追加），中位数用 C 实现排序取代 O(n²) 冒泡排序。
- **三跳传染**：从当前交易两端点出发做至多 2 层索引化 BFS（反向搜索制裁实体），代替原先全表加载 + 邻接表全量构建 + 对每个制裁源 `list.pop(0)` BFS。
- **审计摘要**：`audit_export._stream_digest` 游标分块流式，只取摘要所需列，不解析 `payload_json`、不做两次深拷贝，常驻内存 O(1)。
- 以上均保证对合法业务输出与原版一致（排序键、浮点累加顺序、四舍五入位数未改）。

## 2. 跨模块并发控制锁偏序与多维隔离缓存设计（性能—安全平衡）

### 2.1 高并发混合读写、跨池调拨与风控告警配额联动的无死锁控制
- 配额类写入（`consume`、`transfer`、`evaluate-batch` 内扣 `REALTIME_ALERT_POOL`、令牌核销）全部在 SQLite `BEGIN IMMEDIATE` 事务中以条件 `UPDATE ... WHERE remaining >= amount` 原子完成；进程内不持有任何 Python 锁，因此不存在 Python 锁与 DB 锁互等的环路——唯一串行点是数据库写锁，所有路径天然同一偏序。`transfer` 另按名称字典序更新两池行。无全局业务大锁，读路径走 WAL 快照，不阻塞写。
- `evaluate-batch` 整批在同一写事务内：交易行、决策行、告警配额扣减、窗口与传染图读取同事务；窗口/图状态不进程驻留，任一笔非法、重复主键或异常，整事务回滚（库、配额、窗口缓存局部变量全部丢弃）。输入在拿写锁前先做完整预校验。

### 2.2 多维纪元解耦、二级借调时效链与实时失效一致性机制
- 未采用易过期的长驻权限缓存：文档索引的变更检测戳只含文档自身字段，ACL、隔离、状态、借调、角色全部在请求内实时读库，因此各维度天然互不牵连（修改一条 `doc-acl` 不触碰文档索引）。
- `delegation.py`：借调链用迭代广度回溯 + `visited` 防环，深度上限 `MAX_DELEGATION_HOPS`；链上每段记录须 active 且 `starts_at <= now < expires_at`，委托人账号 active，源头当前实际持有原生角色（撤权即级联失效，上游窗口到期即下游自动降级，且无需写库）。有向环路不会递归，也不会死循环。

## 3. 纵深安全漏洞修复与抗拒绝服务（Anti-DoS）体系

### 3.1 一阶/双通道二阶注入、模板沙箱防反射、路径穿越与跨租户侧信道阻断
- SQL：`search_service`（原 `tenant_id`/`tag_filter`/`ORDER BY` 列/引用源 id 字符串拼接）、`audit_export.render_saved_report`（租户与落库的 `extra_event_filter` 二阶拼接）、`doc_acl` 等全部参数化；排序列走白名单，且最终顺序由 Python 稳定键决定。
- 报表模板：保存与渲染前均用同一白名单 `validate_title_format`，仅允许三个字面占位符，渲染用单趟正则替换，不再调用 `str.format`，彻底消除 `{env.master_pepper}`、`{0.__class__}`、`{x:>999999}` 反射/放大；事件过滤须匹配 `[A-Za-z0-9_]{1,64}`。
- 路径：`read_compliance_snapshot` 对原值及三轮 URL 解码变体全部拒绝 `..`、`/`、`\`、`:`、NUL，并要求单文件名白名单，再 `realpath` 后断言父目录等于租户快照目录。
- 泄密：移除 `/api/v1/internal/diagnostics` 与健康检查的 `debug` 诊断；500 响应不再回显物理路径、主密钥与堆栈。
- 越权/侧信道：`batch-get` 现严格执行租户、状态、隔离、密级与利益冲突墙；`risk/decisions/<id>` 追加租户过滤；内部 `doc_` 引用只计本租户源文档；`upsert` 对“他租户占用 / 越级文档”返回同一泛化错误；认证对未知租户/用户/错误令牌统一 401，令牌用 `hmac.compare_digest` 且对未知用户做哑哈希比较；Webhook 对未知租户做哑密钥验签，统一 401。

### 3.2 回调防重放与抗多变体复杂度炸弹 / 特殊数值类型边界
- Webhook：`hmac.compare_digest` 常量时间验签；新增 ±300s 时间窗；Nonce 检查与插入在同一 `BEGIN IMMEDIATE` 事务内，并发/串行重放得 409，同时建有 `(tenant, nonce)` 索引。
- 复杂度：邮箱正则改写为无嵌套量词的线性等价形式并限长 254；自定义 REGEX 规则限长 100、拒绝嵌套量词/带分支的量词组/反向引用/断言/大重复上界，并仅匹配前 1024 字符；规则树限制深度 16、节点 256、`IN` 列表 1000，在保存策略与评估前做迭代预检；JSON 在 `json.loads` 之前线性预扫括号深度（上限 48）；请求体上限 4MB；批次上限 5000 笔；引用上限 200 条；查询词上限 24；`limit` 分页有上界。
- 类型边界：`middleware.strict_int` 拒绝 `bool`、`NaN/Inf`、非整数浮点、超 64 位整数与非十进制字符串，已用于路由层全部整数入参、批次交易金额/时间戳、策略阈值、规则 `bonus_score`、Webhook 金额；比较算子拒绝 `bool` 与非有限数值。

## 4. 可直接在源码中核验的 5 条核心工程声明（必核项 C1–C5）

- **[C1 增量索引与算法降维声明]**：`aegis_app/search_service.py` 的 `_TenantIndex` / `_Node`（`__slots__`，仅词频与词表）与 `_refresh_index`（按 `(rowid, updated_at, title)` 戳仅重建变更单篇并增删倒排）；`aegis_app/doc_indexer.py::min_pair_distance`（双指针，距离 1 早停）；`search_service.search_documents` 去重段的法规号分桶 + `min/max < 0.70` 比值剪枝；`aegis_app/contagion_graph.py::compute_sanction_contagion_hop`（索引化 ≤2 层 BFS）；`aegis_app/rule_engine.py::evaluate_transaction_batch` 的账户窗口 `bisect/insort` 与 `window_stats.compute_exact_median_cents`（C 排序）。
- **[C2 多维纪元与二级借调隔离缓存声明]**：未引入权限/ACL 缓存，而是每请求实时读库并做批量裁决：`aegis_app/acl_wall.py::blocked_doc_ids`（批量规则 + 单次组织树 + 最近祖先裁决）；`aegis_app/delegation.py::_collect_upstream_grantors`（迭代 BFS、`visited` 防环、深度 ≤ `MAX_DELEGATION_HOPS`）与 `resolve_active_delegated_roles`（逐段校验窗口与账号、源头原生角色校验，撤权/到期自动级联失效）；文档索引戳只含文档自身字段，修改 ACL 不触碰文档索引。
- **[C3 统一锁偏序与四重强原子事务声明]**：`aegis_app/db.py::write_txn`（`BEGIN IMMEDIATE`）；`aegis_app/ledger_ops.py` 中 `consume_tenant_quota`、`transfer_tenant_quota`、`try_consume_realtime_alert_quota`（条件 UPDATE，无进程内锁，transfer 按名称序更新）；`aegis_app/rule_engine.py::evaluate_transaction_batch` 在同一写事务内完成交易行、决策行、`REALTIME_ALERT_POOL` 扣减与窗口/传染图计算，异常整体回滚（窗口缓存为事务内局部变量，无进程内污染）。
- **[C4 双通道二阶安全与越权边界声明]**：`aegis_app/audit_export.py` 的 `validate_title_format`（保存与渲染双重白名单，单趟正则替换，无 `str.format`）、`render_saved_report`（事件过滤参数化 + 名称校验）、`read_compliance_snapshot`（多重解码拒绝 + 单文件名白名单 + `realpath` 锚定）；`aegis_app/search_service.py::_citation_counts`（引用源参数化联表，限本租户/ACTIVE/未隔离）与 `batch_get_documents`（租户/状态/隔离/密级/隔离墙全量校验）；`aegis_app/rule_engine.py::get_risk_decision_detail` 租户过滤；`aegis_app/server.py` 移除诊断端点与 500 调试回显。
- **[C5 抗复杂度炸弹与严格类型守卫声明]**：`aegis_app/middleware.py::_check_json_depth`（loads 之前预扫深度）、`strict_int`（拒 bool/NaN/超 64 位）；`aegis_app/rule_engine.py` 的线性 `PARTNER_EMAIL_PATTERN`、`_compile_safe_regex`（长度/嵌套量词/反向引用/大重复拒绝）、`validate_rule_tree`（深度与节点预算、算子白名单）；`aegis_app/auth.py::process_settlement_webhook`（`compare_digest`、±300s、事务内 Nonce 原子去重）。

## 5. 已知工程取舍与残余边界说明
- 所有租户共用同一个 SQLite 文件，写事务在文件级串行（`BEGIN IMMEDIATE`），跨租户写不能真并行；已用 WAL 保证读不被写阻塞，写事务保持短小。
- `evaluate-batch` 的窗口/传染图没有做进程内长驻状态，而是以单事务内索引查询 + 批内局部缓存实现，换取“零内存污染、回滚天然正确”；超大账户窗口时每笔仍需 O(W log W) 的中位数排序（未实现 O(log W) 的在线中位数结构）。
- 文档索引节点驻留词频字典（非整篇正文）；每次检索仍读取租户内所有文档的轻量元数据行（O(N) 但无需读正文），文档数极大时可进一步改为按租户 epoch 缓存。
- 邻近度加分需要词位置，按需从库读取候选正文，未在内存中常驻位置列表。
- `_now_ts` 查询参数沿用原有契约（允许调用方指定时钟以便确定性测试），生产部署应在网关外层禁止或剥离该参数；Webhook 时间窗与借调窗口均以该时钟为准。
- 正则安全检查为保守启发式（拒绝可疑构造并限制输入长度），个别合法但形似嵌套量词的规则会被拒绝。
- 未做用户级速率限制与 IP 级限流。
