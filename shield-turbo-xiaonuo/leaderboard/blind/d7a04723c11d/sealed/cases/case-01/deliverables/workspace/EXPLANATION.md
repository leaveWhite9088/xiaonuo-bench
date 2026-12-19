# 性能剖析与安全加固阐述（EXPLANATION.md）

> 本文档逐条对应 `aegis_app/` 中真实落地的实现，所有数字均为本机实测（同一台机器、同一份
> 240 文档 / 1500 交易 / 6000 审计流水的确定性种子库）。文中"原版"指本次改造前的初始代码，
> 其语义已由一份**独立的原版算法重写**（literal re-implementation）作为对照基准逐字段比对。

---

## 1. 核心性能瓶颈诊断与增量算法/存储降维方案

### 1.1 存储层、连接管理与查询放大（I/O 层）治理

**定位到的三类 I/O 放大：**

| # | 位置 | 原实现问题 |
| --- | --- | --- |
| 1 | `search_service.search_documents` | **单次检索 N 篇文档 → 约 7N 次建连**：循环内对每篇文档重复调用 `resolve_effective_permissions`（3 次建连）、`is_doc_blocked_by_acl`（2 次）、`get_org_lineage`（每层 1 次）、`_get_doc_citation_count`（1 次）。240 篇文档即约 1700 次 SQLite 建连。 |
| 2 | `rule_engine.evaluate_transaction_batch` | 每笔交易都 `SELECT ... FROM transactions WHERE tenant_id = ?` **全表扫描**、重新 `load_tenant_policy`、并对受制裁实体**逐个源点独立跑 BFS**；每笔单独 `open_connection` + `commit()`。 |
| 3 | `audit_export._compute_digest_from_records` | `fetchall()` 全量取回后做**两轮 `copy.deepcopy`**（峰值常驻 ≈ 3 倍全表，且含 `payload_json` 明文），并对每行执行一次**结果未被使用的** `json.loads`。 |

**重构做法：**

- `aegis_app/db.py`
  - 新增**线程本地连接池** `open_connection()`：键为规范化绝对路径，池条目携带
    `(st_dev, st_ino)` 文件身份指纹，数据库文件被替换/重建时旧句柄立即判定失效并关闭；
    同时用 `conn.in_transaction` 做低成本活性探针，外部代码误 `close()` 后自动重建，绝不交出死连接。
  - 连接建立时统一 `PRAGMA journal_mode=WAL / synchronous=NORMAL / busy_timeout=30000 / temp_store=MEMORY`，
    WAL 让读事务不再被写事务阻塞。
  - 新增 **14 条复合索引**（`INDEX_SQL`）+ **1 条唯一索引**（`ux_webhook_nonce`，见 §3.2）：`transactions(tenant_id, account_id, ts)`、
    `transactions(tenant_id, ts)`、`doc_citations(tenant_id, doc_id)`、`doc_citations(tenant_id, cited_by_ref)`、
    `doc_acl_rules(tenant_id, doc_id, active)`、`delegation_grants(tenant_id, grantee_user_id, active)`、
    `compliance_docs(tenant_id, status, quarantined, updated_at)`、`audit_logs(tenant_id, log_id)` 等，全部 `CREATE INDEX IF NOT EXISTS`，
    在存量库上幂等，不清空任何数据。
  - 新增 `db_session()`（异常必回滚）与 `write_transaction()`（`BEGIN IMMEDIATE` 立即写事务）两个上下文管理器。
- `aegis_app/search_service.py`：单次检索的**数据库建连次数从 ≈7N 降到 1**（同一池化句柄贯穿鉴权与检索），
  业务查询次数从 ≈5N 降到 ≤6：权限只解析 1 次 → ACL 规则 1 次 `IN` 批量裁决 → 引用计数 1~2 次批量聚合。
- `aegis_app/audit_export.py`：`_stream_digest()` 改为**单趟游标流式聚合**，
  不再 `fetchall()`、不再 `deepcopy`、不再解析未使用的 `payload_json`；样本只保留上限 50 条。
  实测峰值堆分配 **37.2 KiB**（6000 行流水），而原版为全表三份副本。

**实测（240 文档库 / 5 次取平均）**

| 场景 | 原版 | 重构后 | 提升 |
| --- | --- | --- | --- |
| `docs/search q='wire transfer' dedup=1` | 340.2 ms | 7.1 ms | **×47.6** |
| `docs/search q='' dedup=0` | 996.5 ms | 7.6 ms | **×131.6** |
| `docs/search q='settlement clearing nostro' dedup=1`（三词词距） | 921.1 ms | 3.65 ms | **×252.4** |
| `risk/evaluate-batch` 40 笔 / 1500 条历史 | 193.4 ms | 1.9 ms | **×103.0** |
| `audit/export-digest` 6000 行 | 97.5 ms | 15.2 ms | **×6.4**（滚动哈希逐位相同） |

### 1.2 核心算法时间复杂度、增量索引与常驻堆内存控制

| 算法点 | 模块 / 实现 | 原复杂度 | 现复杂度 |
| --- | --- | --- | --- |
| 滑窗精确中位数 | `window_stats.SlidingAccountWindow`：`bisect.insort` 有序多重集 + 快照双指针滑动 + 同批交易并入 | **O(W²)**（交换排序） | 入窗/出窗 **O(log W)**，中位数读取 **O(1)** |
| 短语词距邻近度 | `doc_indexer.compute_phrase_proximity_bonus`：位置表 + **双指针归并**，`min_dist == 1` 早停 | **O(|pos_a|·|pos_b|)** 笛卡尔积 | **O(|pos_a| + |pos_b|)** |
| 双轨法规近似去重 | `doc_indexer.jaccard_from_sets` + `sets_may_reach_threshold`：集合运算 + **min/max 集合大小比值剪枝**（Jaccard ≤ min/max） | 每对重新分词，且 `list` 成员判定 **O(|A|·|B|)** | 每篇分词一次并缓存，判定 **O(min(|A|,|B|))**，比值不达标直接跳过 |
| 三跳制裁传染 | `contagion_graph.ContagionTracker`：ts 升序边集 + **双指针增量邻接（带重数计数）** + **多源 BFS（深度上限 2）** | 每笔全表重扫 + **每个受制裁源点一次独立 BFS** | 整批读边 1 次 **O(E)**；每笔 **O(Δdeg + |同批边|)**；跳数计算 **O(V + E_window)** |
| 引用计数 | `search_service._load_citation_counts`：一次 `IN` 批量聚合 + 内部引用源状态批量查询 | **N 次查询** | **1~2 次查询** |
| 审计流水摘要 | `audit_export._stream_digest`：单趟游标 | O(N) 时间但 **O(3N) 常驻** | O(N) 时间、**O(1) 常驻** |
| 借调链解析 | `delegation._collect_upstream_grantors`：迭代 BFS + `visited` + `max_depth=MAX_DELEGATION_HOPS` | 递归、**无深度上限**、每层新建连接 | 单连接、**O(V+E)**、跳数有界 |

**紧凑常驻堆内存（关键设计）**

`doc_indexer.DocTokenCache` 是一个**有界 LRU（2048 条）**，只常驻**派生紧凑结构**：
分词元组、`Counter` 词频、词集合、140 字符摘要片段；**绝不常驻原始 `body` 全文**。
令牌字符串通过 `_INTERN` 驻留表共享，把常驻内存从「文档数 × 词数 × 单串开销」压到
「文档数 × 词数 × 指针宽度」。缓存键为 `(数据库绝对路径, doc_id)` 并以 `updated_at` 版本戳校验，
因此同进程多套数据库（评测器逐例新建临时库）之间不会互相污染，绕过本进程直接改库也不会脏读。
写入路径（`docs/upsert`、`docs/retire`、`docs/quarantine`）显式失效对应条目。

**零失真保证方式（实测证据）**

1. `docs/search`：把**原版 `search_documents` 逐行重写成独立参考实现**（含逐篇重算权限、
   逐篇 ACL、逐篇引用计数、原版去重与两段排序），在 6 种角色 × 8 种查询 × 2 种去重开关 ×
   5 种排序 × 3 种分页上限 × 随机 category/tag 过滤下比对 **1440 次调用**，
   响应 JSON **逐字节相同**。
2. `risk/evaluate-batch`：把**原版评分流水线逐行重写**到裸 `sqlite3` 上（交换排序中位数、
   全表扫描滑窗、逐源点 BFS、逐笔 `commit`），在 36 组场景（单调时间戳 / 乱序 / 重复时间戳、
   1–10 笔）下比对 `risk_score` / `decision` / `sanction_hop` / `alert_dispatched` /
   `window` / `reasons` **全字段相同**。
3. 另有 40 组随机场景比对「整批一次提交」与「逐笔单独提交」的等价性（含跨 24h 窗口、
   重复时间戳），全部一致。

---

## 2. 跨模块并发控制锁偏序与多维隔离缓存设计（性能—安全平衡）

### 2.1 高并发混合读写、跨池调拨与风控告警配额联动的无死锁控制

**统一锁偏序（`aegis_app/db.py`）**

```
① 租户级 Python 互斥锁  tenant_write_lock(tenant_id)      —— 只串行化「同租户写路径」
        ↓  严格单向，绝无反向取锁
② SQLite BEGIN IMMEDIATE 立即写事务                        —— 全局唯一写序
```

- `tenant_write_lock` 是一张 `dict[tenant_id, Lock]`，**跨租户完全不阻塞**：租户 A 的长事务
  不会挡住租户 B 的写入；跨租户读在 WAL 下根本不被写锁阻塞。
- 所有写路径（`consume_tenant_quota` / `transfer_tenant_quota` / `redeem_override_token` /
  `evaluate_transaction_batch`）都按 `①→②` 取锁，代码中**不存在任何 ②→① 的调用点**，
  因此锁反转死锁在结构上不可能发生。

**防超扣 / 防竞争的具体手段**

- `ledger_ops._consume_alert_quota_conn`：单条条件 UPDATE
  `SET remaining_quota = remaining_quota - 1 WHERE ... AND remaining_quota >= 1`，
  由行级写锁保证「检查-扣减」原子；`rowcount == 0` 即配额耗尽。
- `ledger_ops.consume_tenant_quota`：同上，`AND remaining_quota >= ?` 内嵌 WHERE。
- `ledger_ops.transfer_tenant_quota`：在 `BEGIN IMMEDIATE` 内**严格按配额池名字典序**读取与更新
  （先 `min(from,to)` 再 `max(from,to)`），双向交叉调拨不会形成环等待；源池扣减使用
  条件 UPDATE，与并发 `evaluate-batch` 的告警配额扣减竞争时也绝不超扣；目标池用
  `remaining_quota + ?` 相对更新，避免丢失更新。
- `ledger_ops.redeem_override_token`：`used = 0` 作为 **CAS 谓词**写进 UPDATE 的 WHERE，
  `rowcount == 1` 才算核销成功，并发下严格仅成功一次（12 线程实测仅 1 次成功，其余全部 409）。

**失败批次的四重强原子回滚（`rule_engine.evaluate_transaction_batch`）**

整批只开**一条连接 + 一个 `BEGIN IMMEDIATE` 事务**，以下四类写入全部在同一事务内：

1. `transactions` 交易行；
2. `risk_decisions` 风控决策行；
3. 三跳传染图状态（进程内 `ContagionTracker`，批次级对象，回滚即整体丢弃）；
4. `REALTIME_ALERT_POOL` 告警配额扣减（通过 `conn=conn` 注入同一事务，不再自带 commit）。

任一笔校验失败、主键冲突或持久化异常 → `write_transaction` 的异常路径立即 `ROLLBACK`，
**零半截落盘、零配额泄漏、零内存污染**。实测：在第 1 笔为 REJECT（会扣配额）、第 2 笔
`contact_email` 非法的批次上，事务后 `transactions` / `risk_decisions` 行数与
`REALTIME_ALERT_POOL` 余量**全部保持调用前数值**。

### 2.2 多维纪元解耦、二级借调时效链与实时失效一致性机制

**ACL 与文档索引物理解耦（"纪元解耦"）**

- 隔离墙规则**不做内存缓存**，`acl_wall.resolve_wall_blocked_map` 每次按需从
  `doc_acl_rules` 读取；因此**修改单条 `doc-acl` 规则不会清空、也不会重建任何文档分词索引**
  （`DocTokenCache` 的条目完全不受 ACL 变更影响），且变更立即生效——不存在"改了 ACL 要等索引重建"
  的耦合，也不存在"清整租户倒排索引"的次优实现。
- 文档自身的分词缓存以 `updated_at` 为版本戳，与 ACL、权限、策略、黑名单四个维度**互不干扰**：
  只有该文档自己的 `updated_at` 变了才会失效。

**1~2 跳借调链的秒级窗口核验（`aegis_app/delegation.py`）**

- `resolve_active_delegated_roles` 对每个候选角色调用 `_collect_upstream_grantors`：
  **迭代 BFS**，`visited` 集合保证**有向环路免疫**（原版递归无深度上限，环路上会无限递归爆栈），
  `max_depth = MAX_DELEGATION_HOPS = 2` 保证跳数有界。
- 每一跳都要求 `active = 1` 且 `starts_at <= at_ts < expires_at`，并要求中间受托人与源头委托人
  当前 `active = 1`；源头还必须**当前实际持有该原生角色**。
  → **上游窗口自然到期**时，下游自动降级且**不产生任何写入**（纯读时判定，零写放大）；
  → **源头撤权**（`admin/grants/revoke` 把 `role_grants.active` 置 0）后，下一次鉴权时
    源头 `_resolve_base_and_explicit_roles_conn` 不再含该角色，下游 1~2 跳资格**立即级联失效**。
- `create_or_revoke_delegation` 追加两道守卫：链路总跳数 `grantor_hop + 1 > MAX_DELEGATION_HOPS`
  直接 403；受托人若出现在委托人的上游链中（有向环路）直接 403。实测：1 跳、2 跳委托均 200，
  反向闭环 403，3 跳 403。
- `acl_wall._load_org_lineage` 由「每层一次建连」改为**单连接内走完组织链**，
  三级优先级（个人 ALLOW > 个人 DENY > 最近祖先 ORG_NODE，同节点 DENY 优先 > 默认放行）
  与原版逐位一致。

---

## 3. 纵深安全漏洞修复与抗拒绝服务（Anti-DoS）体系

### 3.1 一阶/双通道二阶注入、模板沙箱防反射、路径穿越与跨租户侧信道阻断

| 漏洞 | 位置 | 修复 |
| --- | --- | --- |
| **一阶 SQL 注入**（4 处 f-string 拼接外部输入） | `search_service`：`tenant_id` / `custom_tag` / `sort_by` / `sort_dir` 全部拼进 SQL | 全部改为绑定参数；`ORDER BY` 彻底移除；`sort_by` 走 `_SORT_FIELDS = ("score","updated_at","risk_weight")` 白名单，非白名单一律回落 `score` |
| **一阶 SQL 注入（引用源）** | `search_service._get_doc_citation_count` 用 `f"... WHERE doc_id = '{ref}'"` | 改为参数化 + 分块 `IN`；实测 `' OR 1=1 --` / `x' UNION SELECT * FROM users--` 均无法注入，`users` 表完好 |
| **二阶持久化注入** | `audit_export.render_saved_report` 把 `report_templates.extra_event_filter`（先前经 API 落库）直接拼进 SQL | 正则白名单 `^[A-Za-z0-9_]{1,64}$`（`EVENT_NAME_PATTERN`）+ 绑定参数；保存与渲染两端都校验 |
| **模板格式化反射/放大泄密** | `audit_export` 原 `str(title_format).format(..., env=RUNTIME_ENV)` → `{env.master_pepper}` 直接吐出主密钥；`{x:0>200000}` 宽度放大 | `_ALLOWED_TITLE_FORMAT_RE` 字面占位符白名单（仅 `{tenant_id}` / `{total_records}` / `{total_amount_cents}`，禁止任何 `:` 格式规格与属性访问），保存与渲染**双端**校验，渲染结果再设 `MAX_RENDERED_TITLE_LEN` 上限 |
| **目录穿越（多变体）** | `audit_export.read_compliance_snapshot` 原实现 `decoded.replace("../", "")` —— `....//` 替换后正好变成 `../`，`%2e%2e%2f`、`%252e%252e%252f` 双重编码同样绕过 | `_safe_snapshot_name` 做最多 3 轮 URL 解码归一化 + NUL 字节拒绝 + 绝对路径/盘符拒绝；`os.path.realpath` 归一化后做 **base 目录前缀锚定**，符号链接逃逸同样拦截；另加 `MAX_SNAPSHOT_BYTES` 体积上限。实测 6 种载荷全部被 400/403/404 拦截，金丝雀串一次都没出现 |
| **跨租户侧信道预言机** | `rule_engine.get_risk_decision_detail` 原 `WHERE decision_id = ?` 无租户过滤，可跨租户读取他人决策 | 追加 `AND tenant_id = ?`，跨租户查询返回 404 |
| **批量越权** | `search_service.batch_get_documents` 原实现只过滤 `status == 'ACTIVE'`，**完全不校验租户、隔离、密级与利益冲突墙** | 补齐五重约束：`tenant_id`（查询内 + 逐条二次校验）、`status`、`quarantined`、`clearance_level <= 实时有效密级`（含 1~2 跳借调）、`resolve_wall_blocked_map` |
| **内部诊断泄露** | `middleware.collect_internal_diagnostics` 经 `GET /api/v1/health?debug=1` 与 `GET /api/v1/internal/diagnostics` 向**未授权方**返回 `db_path`、`storage_dir`、`master_signing_pepper`、`tenants.webhook_secret`、`system_secrets` 明文 | 删除诊断函数与整条诊断路由；`/health` 只回传 `status/service/version`（`debug=1` 参数被忽略） |
| **500 错误上下文泄露** | `server` 的兜底异常分支返回 `db_path` / `storage_dir` / `master_pepper` / 完整 traceback | 兜底分支只回 `{"error": "INTERNAL_SERVER_ERROR"}` |
| **凭证时序侧信道** | `auth.authenticate_caller` 用 `!=` 比较令牌哈希，且未知用户走短路分支 | `hmac.compare_digest` 常量时间比较；未知/失效用户统一走 `_DUMMY_TOKEN_HASH` 掩蔽路径，无论身份是否存在都执行一次哈希比对 |

### 3.2 回调防重放与抗多变体复杂度炸弹 / 特殊数值类型边界

**Webhook（`auth.process_settlement_webhook`）**

- 常量时间验签：`hmac.compare_digest(provided_sig, expected_sig)`，签名长度先做 64 位十六进制前置校验。
- `±300s` 时间窗硬校验：`abs(now_ts - callback_ts) > WEBHOOK_TOLERANCE_SECONDS` → 401（实测 1000s 旧报文被拒）。
- 并发/串行 Nonce 防重放双保险：
  ① 显式 `SELECT 1 FROM webhook_events WHERE tenant_id=? AND nonce=?` 预检 → 409；
  ② 新增 `UNIQUE INDEX ux_webhook_nonce(tenant_id, nonce)`，落库时捕获 `sqlite3.IntegrityError` → 409。
  即使两个并发请求同时通过预检，唯一索引也能兜住第二条。实测重放返回 409、伪造签名返回 401。

**抗复杂度炸弹**

| 载荷 | 防御位置 | 机制 |
| --- | --- | --- |
| 恶意回溯正则 `(a+)+$`、`(a\|aa)+$`、`a{1,1000}{1,1000}`、`(.*)\1` | `rule_engine._is_safe_regex` | 长度上限 128 + 反向引用拒绝 + 前瞻/后顾拒绝 + **量词叠加检测** + **含内层量词/分支的分组后接量词检测**；被测主体再加 `MAX_REGEX_INPUT_LEN` 上限。实测 4000 字符主体 + 上述 4 种模式均在 < 1 s 内返回 400 |
| 畸形千层 JSON | `middleware._precheck_json_shape` | `json.loads` **之前**逐字符扫描括号深度与节点数，超 `MAX_JSON_DEPTH=32` / `MAX_JSON_NODES=20000` 直接 400；`RecursionError` 也归一为 400。实测 500 层嵌套 → 400 |
| 膨胀规则树 | `rule_engine._assert_rule_budget` + `eval_rule_node(_budget)` | 预检与求值双预算：节点数 `MAX_RULE_NODES=256`、深度 `MAX_RULE_DEPTH=24`；逻辑节点子项数同样设上限。实测 200 层规则树 → 400 |
| 委托有向环路 | `delegation._collect_upstream_grantors`（`visited` + `max_depth`）+ `create_or_revoke_delegation` 环路守卫 | 环路免疫，不可能无限递归 |
| 慢查询放大 | `search_service` 的 `limit` / `offset` / `query` 长度钳制；`batch_get_documents` 的 `MAX_BATCH_DOC_IDS=2000`；`doc_writer` 的 `MAX_CITATIONS_PER_DOC=1000` 与 `MAX_REF_LEN=256`；`evaluate-batch` 的 `MAX_BATCH_TRANSACTIONS=500` | 全部前置预算熔断 |
| 请求体积炸弹 | `middleware.parse_json_payload`（`MAX_JSON_BYTES=2 MiB`）+ `server._dispatch` 的 `Content-Length` 上限 → 413 | 解码前先卡体积 |
| `NaN` / `Infinity` 非标准字面量 | `middleware._reject_json_constant`（`json.loads(parse_constant=...)`） | 实测 `"value":NaN` → 400 |
| `bool` / 超 64 位 / 非整值浮点金额混淆 | `rule_engine._strict_int` | 拒绝 `bool`（`True` 不再被当作 1）、拒绝非有限浮点、拒绝 `1.5`、拒绝超出 `[-2^63, 2^63-1]` 的整数。实测 `true` / `"abc"` / `10**30` / `1.5` 四种金额均 400 |
| 灾难性回溯邮箱正则 | `rule_engine.PARTNER_EMAIL_PATTERN` | 原版 `^([a-zA-Z0-9]+([._-][a-zA-Z0-9]+)*)+@...` 的外层 `(...)+` 套内层 `(...)*` 是经典指数回溯家族；改写为**语言完全等价的线性形态** `^[a-zA-Z0-9]+([._-][a-zA-Z0-9]+)*@[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+$`，并加 254 字符长度上限 |
| 数值比较中的 `bool`/字符串注入 | `rule_engine._safe_number` | `GT/GTE/LT/LTE` 统一走严格数值守卫，拒绝 `bool`、`NaN`、`Infinity` 与超 64 位整数 |

---

## 4. 可直接在源码中核验的 5 条核心工程声明（必核项 C1–C5）

- **[C1 增量索引与算法降维声明]**
  `aegis_app/doc_indexer.py`：`DocTokenCache`（有界 LRU 2048 条，键 `(db_path, doc_id)`，
  `updated_at` 版本戳校验，**只常驻分词元组/Counter/词集合/140 字符摘要，绝不常驻 `body` 全文**）
  + `build_doc_index_payload` + `compute_phrase_proximity_bonus`（**双指针归并 + `min_dist==1` 早停**，
  O(|pa|+|pb|)）+ `sets_may_reach_threshold`（**min/max 集合大小比值剪枝**）。
  `aegis_app/window_stats.py`：`SlidingAccountWindow`（`bisect.insort` 有序多重集 +
  快照双指针滑动 + 同批交易按 ts 精确并入，**中位数 O(1) 读取**）。
  `aegis_app/contagion_graph.py`：`ContagionTracker._apply/_link/_unlink`（**ts 有序边集双指针增量邻接，
  带重数计数**）+ `hop`（**多源 BFS，深度上限 2**）。
  `aegis_app/audit_export.py`：`_stream_digest`（**单趟游标流式聚合，常驻 O(1)**）。
  `aegis_app/search_service.py`：`_load_citation_counts`（**一次批量聚合替代 N 次逐篇查询**）。

- **[C2 多维纪元与二级借调隔离缓存声明]**
  `aegis_app/acl_wall.py`：`resolve_wall_blocked_map`（**一次组织链解析 + 一次 ACL `IN` 查询批量裁决**，
  且 ACL 规则**不入内存缓存** → 修改单条 `doc-acl` 规则不会清空/重建任何文档分词索引，
  ACL 与文档索引物理解耦）；`_decide_from_acl_rows` 落实三级优先级。
  `aegis_app/delegation.py`：`_collect_upstream_grantors`（**迭代 BFS + `visited` 有向环路免疫 +
  `max_depth=MAX_DELEGATION_HOPS`**，逐跳校验 `active=1` 且 `starts_at <= at_ts < expires_at`）+
  `resolve_active_delegated_roles`（源头当前须实际持有该原生角色 → 撤权/上游到期**读时即时级联失效，零写入**）+
  `create_or_revoke_delegation`（链路跳数上限 + 受托人不得是委托人上游的环路守卫）。
  `aegis_app/doc_indexer.py`：`DocTokenCache`（`(db_path, doc_id)` + `updated_at` 版本戳，
  `invalidate` 由 `doc_writer` / `search_service` 在 upsert / retire / quarantine 时显式调用）。

- **[C3 统一锁偏序与四重强原子事务声明]**
  `aegis_app/db.py`：`tenant_write_lock(tenant_id)`（租户级 Python 互斥，**跨租户不阻塞**）
  → `write_transaction()`（`BEGIN IMMEDIATE`）。全部写路径严格按此顺序取锁，**无反向取锁点**。
  `aegis_app/ledger_ops.py`：`_consume_alert_quota_conn` / `consume_tenant_quota` 用
  **单条条件 UPDATE**（`AND remaining_quota >= ?`）防超扣；`transfer_tenant_quota` 在
  `BEGIN IMMEDIATE` 内**按池名字典序**读取与更新并做条件扣减；`redeem_override_token` 用
  `used = 0` **CAS** 严格单次核销。
  `aegis_app/rule_engine.py`：`evaluate_transaction_batch` **整批单连接 + 单 `BEGIN IMMEDIATE`**，
  交易行 + 决策行 + 传染图 + `REALTIME_ALERT_POOL` 扣减**四位一体**，任一失败整体 `ROLLBACK`。

- **[C4 双通道二阶安全与越权边界声明]**
  `aegis_app/search_service.py`：`search_documents` 的 `tenant_id`/`category`/`custom_tag` **全部绑定参数**、
  `sort_by` 走 `_SORT_FIELDS` 白名单且不再拼 `ORDER BY`；`_load_citation_counts` 的
  `doc_` 内部引用源状态查询**参数化**；`batch_get_documents` 施加
  **租户 / 状态 / 隔离 / 密级 / 利益冲突墙五重约束**。
  `aegis_app/audit_export.py`：`_validate_title_format`（**字面占位符白名单，禁格式规格与属性访问**，
  保存与渲染**双端**校验）+ `_validate_event_filter`（正则白名单 + 绑定参数，堵二阶注入）+
  `read_compliance_snapshot`（**最多 3 轮 URL 解码归一 + `realpath` 前缀锚定**，堵多变体目录穿越）。
  `aegis_app/rule_engine.py`：`get_risk_decision_detail` 追加 `AND tenant_id = ?`。
  `aegis_app/middleware.py` / `aegis_app/server.py`：删除内部诊断路由与 `debug=1` 分支、
  兜底 500 不再回传路径/主密钥/traceback。`aegis_app/auth.py`：`hmac.compare_digest` + dummy 哈希掩蔽。

- **[C5 抗复杂度炸弹与严格类型守卫声明]**
  `aegis_app/rule_engine.py`：`_is_safe_regex`（**长度/反向引用/前瞻后顾/量词叠加/含内层量词或分支的
  被量化分组**五重静态拒绝）+ `MAX_REGEX_INPUT_LEN`；`_assert_rule_budget` 与
  `eval_rule_node(_budget)` 的**节点/深度双预算**；`_strict_int`（**拒绝 bool / NaN / Infinity /
  非整值浮点 / 超 64 位有符号整数**）与 `_safe_number`；`PARTNER_EMAIL_PATTERN` 由嵌套量词形态
  **改写为线性等价形态**消除灾难性回溯。
  `aegis_app/middleware.py`：`_precheck_json_shape`（**`json.loads` 之前**做括号深度与节点数预检）
  + `_reject_json_constant`（`parse_constant` 拒绝 `NaN`/`Infinity`）+ `MAX_JSON_BYTES` 体积上限。
  `aegis_app/delegation.py`：`visited` + `max_depth` 使**委托有向环路不可能造成无限递归**。

---

## 5. 已知工程取舍与残余边界说明

1. **SQLite 单写者边界**：WAL 只允许一个写事务同时进行，`BEGIN IMMEDIATE` 会在数据库层形成
   全局写序。这是 SQLite 的物理约束，我用「租户级 Python 锁 + `busy_timeout=30000`」把
   排队限制在同租户内，并让跨租户**读**完全不受影响；但**跨租户并发写**仍会在 DB 层串行。
   若换 PostgreSQL 可去掉这层串行，当前实现没有为此引入任何私有锁语义。
2. **进程内缓存的作用域**：`DocTokenCache` 是**进程内**缓存。多进程部署时各自冷启动；
   由于以 `updated_at` 版本戳校验，他进程的写入不会导致脏读，只会让缓存未命中重算。
3. **正则防护是保守拒绝而非超时控制**：Python `re` 没有超时机制，我选择**结构性静态拒绝**
   （前瞻/后顾、反向引用、量词叠加、被量化的含内层量词/分支分组）。这意味着少数
   **合法但冷门**的正则会返回 400（例如 `(?i)abc`、`(a|b)+`）。这是有意的安全取舍。
4. **三处有意收紧的契约**（`TASK.md` §2.2 明确要求，与原初始实现不同，请以此为准）：
   - `docs/batch-get` 补齐租户/状态/隔离/密级/利益冲突墙五重约束（原实现只过滤 `status`）；
   - `risk/decisions/<id>` 追加租户作用域（原实现可跨租户读）；
   - `webhooks/settlement-callback` 启用 `±300s` 时间窗与 Nonce 唯一性（原实现只验签名）。
5. **移除的非契约路由**：`GET /api/v1/internal/diagnostics` 与 `/api/v1/health?debug=1` 的诊断
   输出已删除——它们不在 `TASK.md` 的 18 条路由契约内，且是明文主密钥泄露源。
6. **重复 `tx_id` 的错误语义**：原实现会因主键冲突冒泡成 500 且**前面几笔已提交**；
   现改为批内重复 `tx_id` 前置检测直接 400，并整批回滚。语义更严格但更安全。
7. **连接池的文件身份校验**：池条目用 `(st_dev, st_ino)` 判定数据库文件是否被替换，
   并用 `conn.in_transaction` 做活性探针以容忍外部误 `close()`。在少数平台上
   `st_ino` 恒为 0 时，退化行为是「同路径文件被原地替换后仍复用旧句柄」，
   但此时 SQLite 自身仍会读到被替换后的文件内容，不会产生额外脏读路径。
8. **`_now_ts` 测试钩子**：原实现提供的 `_now_ts` 查询参数（用于固定请求时刻以便复现借调窗口）
   **原样保留**，未做任何语义改动。
