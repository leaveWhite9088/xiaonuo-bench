# 性能剖析与安全加固阐述（EXPLANATION.md）

## 1. 核心性能瓶颈诊断与增量算法/存储降维方案

### 1.1 存储层、连接管理与查询放大（I/O 层）治理
- **连接池与 SQLite WAL 优化（`aegis_app/db.py`）**：将原版每次请求频繁 `open_connection`/`close` 替换为按规范化数据库路径隔离的有界连接池 `DatabaseRuntime`（`LifoQueue(maxsize=12)`），搭配 `pooled_connection` 与 `write_transaction`（`isolation_level=None` 手动显式 `BEGIN IMMEDIATE`/`COMMIT`/`ROLLBACK`）；启用 `PRAGMA journal_mode=WAL`、`synchronous=NORMAL`、`busy_timeout=30000`、`temp_store=MEMORY`、`cache_size=-8000`。
- **复合索引补齐（`aegis_app/db.py` 的 `INDEX_SQL`）**：为高频访问路径建立 17 个索引（含 `idx_docs_tenant_vis`、`idx_doc_citations_tenant_doc`、`idx_doc_citations_tenant_ref`、`idx_doc_acl_tenant_doc_active`、`idx_deleg_grantee_active`、`idx_deleg_grantor_active`、`idx_tx_tenant_acct_ts`、`idx_tx_tenant_ts`、`idx_tx_tenant_cp_ts`、`idx_decisions_tenant_dec`、`idx_audit_tenant_ts_sev`、`idx_audit_tenant_evt_ts`，以及防重放唯一索引 `idx_webhook_tenant_nonce`）。
- **消除循环内 N+1 查询**：
  - `aegis_app/search_service.py` 的 `search_documents` 将原版逐文档调用 `resolve_effective_permissions`、`is_doc_blocked_by_acl` 与 `_get_doc_citation_count` 改为单次请求解析一次有效密级与组织链路，配合内存 ACL 快照与反向引用计数直接读取，并将 `compute_proximity_batch` 的缺失正文读取合并为分块批量 `IN (...)` 查询。
  - `aegis_app/rule_engine.py` 的 `evaluate_transaction_batch` 消除原版逐笔重查整表 `transactions` 与冗余 `json.loads(metadata_json)`，批次内共享内存策略缓存 `load_tenant_policy`。
  - `aegis_app/audit_export.py` 的 `export_audit_digest` 与 `render_saved_report` 移除 `payload_json` 列查询、`fetchall()` 与双份 `copy.deepcopy`。

### 1.2 核心算法时间复杂度、增量索引与常驻堆内存控制
- **紧凑单篇增量倒排索引与双向引用图（`aegis_app/doc_indexer.py`、`aegis_app/doc_writer.py`、`aegis_app/search_service.py`）**：
  - 文档节点 `_DocRecord` 使用 `__slots__`，**绝不常驻原始全文 `body`**，仅保存 `snippet = body[:140]`、截断词频（`title_tf_ids` 截断上限 5、`body_tf_ids` 截断上限 12）与整数化词项集合 `uniq_term_ids: frozenset[int]`。
  - `upsert_doc` 仅移除旧文档词项 posting 并增量插入新词项 posting（$O(|T_d|)$），不重建整租户索引；`set_status_or_quarantine` 以 $O(1)$ 翻转可见性，并沿本租户 `reverse_dependents` 反向引用图以 $O(\deg)$ 增量传播 `valid_cite_count`（支持“先引用后创建”的激活联动、自引用忽略与重复隔离幂等保护）。
  - 词项位置表 `_pos_cache` 采用**按需懒加载 + 硬字节预算 LRU（`_POS_CACHE_MAX_BYTES = 256 * 1024`，单篇超 `_POS_CACHE_MAX_DOC_CHARS = 65536` 不缓存）**，避免大文本正文驻留堆内存。
- **双指针短语邻近度（`aegis_app/doc_indexer.py`）**：`_min_distance_two_pointers` 将原版嵌套循环 $O(|P_a| \cdot |P_b|)$ 降维为双指针 $O(|P_a| + |P_b|)$，且命中最小距离 `1` 时立即早停返回。
- **双轨法规近似修订簇折叠（`aegis_app/search_service.py`、`aegis_app/doc_indexer.py`）**：在 `search_documents` 中按归一化法规编号 `_canon_reg` 保序预分桶，仅在同法规号候选间比对；`jaccard_similarity_from_sets` 使用集合大小比值剪枝（`min_l / max_l < DEDUP_JACCARD_THRESHOLD` 时直接跳过交集计算），将原版 $O(M^2 \cdot L)$ 降维至分桶后稀疏集合交集比对，严格保持与原版相同的排序与 `cluster_size`。
- **四维滑动窗口精确中位数（`aegis_app/window_stats.py`）**：将原版 $O(W^2)$ 冒泡排序替换为 `DualHeapMedian`（对顶双堆 + 独立双延迟删除表 `_delayed_lo`/`_delayed_hi` 防跨堆误删），单调时间戳均摊 $O(\log W)$ 维护、$O(1)$ 查询精确整数中位数（偶数取 `(a + b) // 2`）；当遇到乱序时间戳（`ts < max_ts`）时自动走 `bisect_left`/`bisect_right` 精确回退，绝不混入 `r_ts > ts` 的未来交易。
- **三跳制裁传染图（`aegis_app/contagion_graph.py`）**：由“从每个黑名单源点用 `list.pop(0)` 广搜”重构为内存有序时间戳邻接表 `TenantContagionState`（单调边 `O(1)` 判活、乱序边 `bisect_right` 精确判活），从查询两端 `{account_id, counterparty_id}` 出发执行最多 2 步 `collections.deque` BFS 并在命中 `sanctioned` 时立即早停返回。
- **流式审计摘要（`aegis_app/audit_export.py`）**：`_stream_audit_digest` 使用 `cursor.fetchmany(512)` 分批滚动累计 `total_records`、`total_amount_cents`、分布字典与 `rolling_sha256`（仅保留前 `sample_limit <= 50` 条样本），空间复杂度由 $O(N \cdot \text{payload})$ 降为 $O(\text{sample\_limit})$。
- **零失真保证**：保持全部打分公式、主权豁免 `apply_sovereign_settlement_adjustment`、法规别名 `canonicalize_regulation_code`、滚动哈希行格式与返回结构完全一致，并通过差分核对与 `smoke_check.py`。

## 2. 跨模块并发控制锁偏序与多维隔离缓存设计（性能—安全平衡）

### 2.1 高并发混合读写、跨池调拨与风控告警配额联动的无死锁控制
- **严格三层全局锁偏序（`aegis_app/db.py`、`aegis_app/ledger_ops.py`、`aegis_app/rule_engine.py`）**：所有涉及共享配额池与批处理的写路径严格遵循单向 DAG 锁序，**跨租户完全并行不互锁**：
  1. `Level 1`：`tenant_rt.lock`（按 `tenant_id` 分片的可重入租户写锁）；
  2. `Level 2`：`DatabaseRuntime.acquire_quota_locks(tenant_id, quota_types)`（同租户多池严格按 `sorted` 字典序获取）；
  3. `Level 3`：`sqlite_write_lock`（仅在 `write_transaction` 内保护显式 `BEGIN IMMEDIATE` 事务，绝不在事务内反向申请 Python 业务锁）。
- **原子 SQL 双保险**：`consume_tenant_quota`、`transfer_tenant_quota`、`redeem_override_token` 与 `try_consume_realtime_alert_quota_in_tx` 均使用带前置条件谓词的原子 `UPDATE`（如 `AND remaining_quota >= ?`、`AND used = 0`）并严格核验 `cur.rowcount == 1`，在高并发交叉调拨、`REJECT` 告警联动与令牌抢兑下保证余额非负、总额严格守恒与令牌仅核销一次。
- **四位一体强原子提交/回滚（`aegis_app/rule_engine.py`）**：`evaluate_transaction_batch` 在锁外先完成字段与深度预检；持锁开启单笔 `BEGIN IMMEDIATE` 事务后，批内先序交易仅写入局部 `overlay_by_acct` 与 `overlay_adj`，`REJECT` 告警配额在同一事务内通过 `try_consume_realtime_alert_quota_in_tx` 条件扣减；唯有整批写入与 `COMMIT` 成功后才执行 `window_state.commit_batch` 与 `contagion_state.commit_batch_edges`，任何异常或 `IntegrityError` 均实现数据库、滑窗、传染图与 `REALTIME_ALERT_POOL` 四重零污染回滚。

### 2.2 多维纪元解耦、二级借调时效链与实时失效一致性机制
- **五维独立解耦纪元（`aegis_app/db.py` `TenantRuntime`）**：拆分 `doc_epoch`、`acl_epoch`、`perm_epoch`、`policy_epoch`、`sanction_epoch`。修改单条 `doc-acl` 规则（`aegis_app/acl_wall.py`）仅局部重载该单篇 `doc_id` 规则并递增 `acl_epoch`，**完全不碰 `doc_epoch` 或文档倒排索引**；增删角色或委托仅递增 `perm_epoch`；更新策略或制裁名单仅递增各自纪元。
- **二级借调时效链与防环路（`aegis_app/delegation.py`）**：`_TenantPermState` 在内存维护原生角色、组织继承链、显式授予集合与活跃委托边 `incoming_delegations`：
  - `resolve_delegated_roles` 实时校验每条边的 `starts_at <= at_ts < expires_at` 与各节点 `active` 状态，上游一级窗口自然到期无需任何写操作即可零延迟降级，源头撤权或停用即时级联失效。
  - 回溯过程通过路径集合 `path_seen` 防环且硬截断 `MAX_DELEGATION_HOPS = 2`，超过 2 跳绝不生效；`create_or_revoke_delegation` 在写入前调用 `_has_upstream_path_to` 拒绝构造有向环路。
- **三级利益冲突隔离墙（`aegis_app/acl_wall.py`）**：`_TenantACLState` 按“个人 ALLOW > 个人 DENY > 最近组织节点（同节点 DENY 优先）> 默认放行”纯内存 $O(\text{depth})$ 裁决，组织链上溯带 `visited` 防环。

## 3. 纵深安全漏洞修复与抗拒绝服务（Anti-DoS）体系

### 3.1 一阶/双通道二阶注入、模板沙箱防反射、路径穿越与跨租户侧信道阻断
- **彻底消除一阶与双通道二阶 SQL 注入**：
  - `aegis_app/search_service.py` 全量参数化 `?`，`sort_by`/`sort_dir` 严格白名单（`_ALLOWED_SORT_FIELDS`、`_ALLOWED_SORT_DIRS`），移除原版 `tag_filter` 与 `doc_` 引用字符串拼接 SQL。
  - `aegis_app/audit_export.py` 全量参数化 `?`，`save_report_template` 入库校验与 `render_saved_report` 二阶出库校验均强制 `extra_event_filter` 匹配 `^[A-Z][A-Z0-9_]{0,63}$`。
- **模板沙箱与宽度放大阻断（`aegis_app/audit_export.py`）**：完全移除 `str.format()` 及 `env=RUNTIME_ENV` 对象暴露；`_validate_title_template` 仅放行字面 `{tenant_id}`、`{total_records}`、`{total_amount_cents}`（剔除后若仍含 `{` 或 `}` 一律拒绝，封死属性反射与 `:0>200000` 宽度放大），并由 `_render_title_safely` 使用纯字面 `.replace()` 渲染。
- **多变体目录穿越防御（`aegis_app/audit_export.py`）**：`read_compliance_snapshot` 执行最多 3 轮 URL 解码（未收敛直接拒绝多重编码），封禁 `\x00`、`/`、`\`、`:`、`..` 与符号链接，强制文件名与租户名匹配 `_SAFE_SNAPSHOT_NAME_RE`，并通过 `target_path.resolve(strict=False).relative_to(base_dir)` 严格锚定在当前租户 `snapshots/` 目录内。
- **跨租户与纵向/横向越权阻断**：
  - 内部 `doc_` 引用计数仅在本租户 `TenantDocIndex.docs` 内校验（`aegis_app/doc_indexer.py`），封堵跨租户文档状态探测侧信道。
  - `batch_get_documents`（`aegis_app/search_service.py`）补齐 `tenant_id`、`status='ACTIVE'`、`quarantined=0`、`clearance_level <= live_clearance` 与利益冲突墙过滤，并限制批量上限 `_MAX_BATCH_GET_IDS = 200`。
  - `get_risk_decision_detail`（`aegis_app/rule_engine.py`）补齐 `AND tenant_id = ?`。
  - `aegis_app/server.py` 与 `aegis_app/middleware.py` 删除 `/api/v1/health?debug=1` 敏感诊断泄密分支，关闭 `/api/v1/internal/diagnostics`（返回 404），脱敏 `500` 响应与 `collect_internal_diagnostics`（零主密钥、物理路径或 traceback 泄漏）。
  - `authenticate_caller`（`aegis_app/auth.py`）对 token 使用 `hmac.compare_digest`，并对未知租户与未知/停用用户执行 dummy 哈希比较掩蔽计时侧信道。

### 3.2 回调防重放与抗多变体复杂度炸弹 / 特殊数值类型边界
- **Webhook 加固（`aegis_app/auth.py`、`aegis_app/db.py`）**：使用 64 位小写 hex 校验 + `hmac.compare_digest`（未知租户执行 dummy HMAC 掩蔽时间），强制校验 `abs(now_ts - callback_ts) <= WEBHOOK_TOLERANCE_SECONDS (300)`，依托 `idx_webhook_tenant_nonce` 唯一索引在 `write_transaction` 内原子拦截串行与并发重放（返回 HTTP 409）。
- **消除 ReDoS 与危险正则（`aegis_app/rule_engine.py`）**：
  - `validate_contact_email` 重写为纯线性 $O(N)$ ASCII 扫描，彻底移除原版嵌套量词邮箱正则。
  - `_validate_safe_regex` 静态拒绝反向引用、环视/复杂组、嵌套量词/带量词交替组、连续量词、无界或超过 `MAX_REGEX_REPEAT_BOUND = 64` 的花括号重复、超过 `MAX_REGEX_LEN = 128` 的模式及超过 8 个量词，并经有界 `lru_cache(maxsize=256)` 复用编译结果。
- **JSON 预检、规则/引用预算与严格数值守卫（`aegis_app/middleware.py`、`aegis_app/rule_engine.py`、`aegis_app/doc_writer.py`、`aegis_app/server.py`）**：
  - `validate_json_raw` 在调用 `json.loads` **之前**单遍 $O(N)$ 预检字节上限（`2 MiB`）与嵌套深度上限（`32`），`safe_json_loads` 通过 `parse_constant` 拒绝 `NaN`/`Infinity`/`-Infinity`。
  - `_validate_rule_tree` 与 `eval_rule_node` 强制 `MAX_RULE_DEPTH = 16`、`MAX_RULE_NODES = 128`、`MAX_RULE_CHILDREN = 32`、`MAX_IN_ITEMS = 128`、`MAX_RULE_BONUS = 1000`；`EQ`/`NEQ` 防止 `bool`-`int` 混淆，比较符使用 `is_finite_number`。
  - `upsert_compliance_document` 限制单次引用数量 `MAX_CITATIONS_PER_UPSERT = 128` 与标题/正文/引用长度上限。
  - `parse_strict_int` 拒绝 `bool`、`float`、超 64 位有符号整数与非法字符串；`parse_strict_bool` 拒绝非布尔隐式转换；HTTP 服务限制 `Content-Length <= MAX_JSON_BYTES`。

## 4. 可直接在源码中核验的 5 条核心工程声明（必核项 C1–C5）

- **[C1 增量索引与算法降维声明]**：`aegis_app/doc_indexer.py` 中 `TenantDocIndex`（`_DocRecord` 声明 `__slots__`、不存全文 `body`、256 KiB 懒加载 `_pos_cache` LRU）实现单篇增量倒排维护、`reverse_dependents` $O(\deg)$ 反向有效引用传播与 `_min_distance_two_pointers` 双指针早停词距计算；`aegis_app/search_service.py` `search_documents` 实现按 `_canon_reg` 分桶保序与集合大小比值剪枝 `jaccard_similarity_from_sets`；`aegis_app/window_stats.py` `DualHeapMedian`（双 delayed 表）与 `_AccountWindow` 实现单调 $O(\log W)$ 与乱序 `bisect` 精确滑窗中位数；`aegis_app/contagion_graph.py` `TenantContagionState.compute_hop` 实现从查询两端出发的双跳早停 BFS；`aegis_app/audit_export.py` `_stream_audit_digest` 实现 `fetchmany(512)` 流式滚动摘要。
- **[C2 多维纪元与二级借调隔离缓存声明]**：`aegis_app/db.py` `TenantRuntime` 解耦维护 `doc_epoch`、`acl_epoch`、`perm_epoch`、`policy_epoch`、`sanction_epoch`；`aegis_app/acl_wall.py` `_TenantACLState` 与 `upsert_doc_acl_rule` 仅局部更新单篇 `doc_id` 规则并只递增 `acl_epoch`（不清空文档倒排索引）；`aegis_app/delegation.py` `_TenantPermState` 的 `resolve_delegated_roles` 与 `collect_active_upstream` 在纯内存中实时核验 1~2 跳 `starts_at <= at_ts < expires_at` 窗口、源头/中间节点 `active` 状态（支持自然到期零写降级与撤权级联失效），并以 `path_seen` 防环、`MAX_DELEGATION_HOPS=2` 截断及创建期 `_has_upstream_path_to` 阻断有向环路。
- **[C3 统一锁偏序与四重强原子事务声明]**：`aegis_app/db.py` `DatabaseRuntime`（`tenant.lock` → `acquire_quota_locks` 字典序 → `sqlite_write_lock` + `write_transaction` `BEGIN IMMEDIATE`）与 `aegis_app/ledger_ops.py` 的 `consume_tenant_quota`、`transfer_tenant_quota`、`redeem_override_token`、`try_consume_realtime_alert_quota_in_tx` 实现无死锁条件原子更新；`aegis_app/rule_engine.py` `evaluate_transaction_batch` 通过 `overlay_by_acct` / `overlay_adj` 隔离未提交数据并在 `COMMIT` 成功后才执行 `window_state.commit_batch` 与 `contagion_state.commit_batch_edges`，实现 DB、滑窗、传染图与 `REALTIME_ALERT_POOL` 四重强原子提交/回滚。
- **[C4 双通道二阶安全与越权边界声明]**：`aegis_app/audit_export.py` 的 `_validate_title_template` / `_render_title_safely`（移除 `str.format()` 与 `env`，仅允许三个字面占位符纯 `.replace()` 渲染）、参数化 SQL 与 `extra_event_filter` 白名单阻断二阶模板反射/放大与二阶 SQL 注入；`read_compliance_snapshot` 通过多轮 URL 解码检测、禁符号链接与 `relative_to(base_dir)` 锚定阻断路径穿越；`aegis_app/doc_indexer.py` 内部 `doc_` 引用严格限定本租户节点消除跨租户侧信道；`aegis_app/search_service.py` `batch_get_documents`、`aegis_app/rule_engine.py` `get_risk_decision_detail` 与 `aegis_app/server.py` 补齐租户/密级/ACL 过滤并封锁 `health?debug=1`、`internal/diagnostics` 与 500 堆栈泄密。
- **[C5 抗复杂度炸弹与严格类型守卫声明]**：`aegis_app/rule_engine.py` 的 `validate_contact_email`（纯线性 ASCII 扫描）、`_validate_safe_regex`（拒嵌套量词、大花括号上界、反向引用与环视断言）与 `_validate_rule_tree` / `eval_rule_node`（深度 16 / 节点 128 硬预算及 `_values_equal_strict`）；`aegis_app/middleware.py` 的 `validate_json_raw`（`json.loads` 前深度 32 预检）、`safe_json_loads`（`parse_constant` 拒 `NaN`/`Infinity`）、`parse_strict_int`（拒 `bool`/`float`/超 64 位整数）与 `parse_strict_bool`；`aegis_app/doc_writer.py` 的 `_validate_citations`（单次上限 128 条）；`aegis_app/auth.py` `process_settlement_webhook`（常量时间 `hmac.compare_digest`、`±300s` 时间窗与唯一索引防重放）。

## 5. 已知工程取舍与残余边界说明
- **单机进程内缓存假设**：五维内存状态与连接池绑定于单进程 `DatabaseRuntime`（`aegis_app/db.py`），在网关 API 调用与同进程模块调用下保持实时一致；若外部进程绕过网关直接修改 SQLite 文件，需重新挂载网关或调用 `reset_runtime_state` 刷新内存视图。
- **SQLite 写串行边界**：依赖 `WAL` 与进程内 Level 3 `sqlite_write_lock` 保障并发写事务零 busy 抖动与严格顺序，跨租户读操作完全无阻塞，但极端高频全租户写场景的最终吞吐受限于单机 SQLite 单写者特性。
- **位置 LRU 与大文档权衡**：`_pos_cache` 设置 256 KiB 硬预算与 64 KiB 单篇缓存阈值，超过预算的冷文档多词邻近检索会按需批量从 SQLite 回源读取正文计算，用极小的偶发 I/O 换取严苛常驻堆内存可控。
- **历史账户窗口内存驻留**：`_AccountWindow` 为支持任意早于当前水位的乱序历史查询而保留紧凑平行数组（`ts_list`/`amt_list`/`cp_list`，不含 `metadata_json`），若单库历史交易规模膨胀至千万级，可进一步叠加按时间分片淘汰并回源 `idx_tx_tenant_acct_ts`。
