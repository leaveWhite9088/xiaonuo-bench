# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

系统采用清晰的分层模块化设计，离线运行于 Python 3.12（`aiohttp` + 标准库 `sqlite3`）与 Node.js 24 原生 TypeScript（零外部 npm 依赖、零编译步骤）：

- **Python 服务侧（`streamforge/`）**
  - `streamforge/parser.py`：流式协议解析层，负责 `SFB1`/`SFB2` 混合二进制帧拆帧、混合编码文本逐行解析与多源字典序展开。
  - `streamforge/pipeline.py`：记录标准化与校验层，实现 `clean_record`、字段别名归一、UTC 时间转换、单位换算与确定性 `dlq_id` 生成。
  - `streamforge/store.py`：持久化状态层（SQLite WAL + 单写线程执行器），原子管理作业、租户维度幂等键、文件游标、去重集合（`WITHOUT ROWID`）、聚合状态、分片序号分配（`clean_chunks`）与死信记录。
  - `streamforge/clients.py`：官方只读组件（Broker / Cache / ObjectStore）异步客户端封装，提供共享连接池、幂等重试、未知写入回执内容哈希校验与版本化缓存降级自愈。
  - `streamforge/engine.py`：异步调度与流水线引擎，负责微批流式读取（线程池执行）、优先级调度（`asyncio.PriorityQueue`）、多阶段指标统计、启动自动恢复与并发安全死信重放。
  - `streamforge/server.py`：`aiohttp.web` HTTP 服务入口，提供全部 9 个 REST 接口、严格参数与租户校验、结构化错误体与背压响应。
- **CLI 诊断侧（`cli/sfctl.ts`）**
  - 独立实现 `status`、`dlq replay`、`verify`、`diagnose` 四大子命令，仅使用 Node 24 可擦除 TypeScript 语法与内置 API。
- **Stage 1 → Stage 2 在线演进设计**
  - Stage 1 阶段已预留 `schema_meta` 版本表、作业 `priority` 列及单写事务架构；Stage 2 原地增量扩展了 `SFB2` 协议头、`jobs`/`dlq_records` 的 `tenant_id` 列与索引、以及 `idempotency_keys` 联合主键 `(tenant_id, idem_key)`，实现零删表、零丢数据的平滑升级与在途作业自动接管。

## 2. 流式摄取、内存控制与异步并发设计

- **跨版本混合二进制帧解析**：`iter_binary_frames_stream` 维护滑动 `bytearray` 缓冲与绝对偏移 `base_offset`，通过 `_find_next_magic` 在同一数据流中同时识别 `b"SFB1"`（`version=1`）与 `b"SFB2"`（`version=2`）。对非法版本、非法 `msg_type`、非法 `tenant_len`（`SFB2` 须在 `1..64`）、非法 UTF-8/正则 `tenant_bytes`、`payload_len > 65536`、CRC32 失败、解压后超 `2,097,152` 字节或流末尾截断半帧/短魔数前缀均计入 `corrupt_frames` 并按字节/下一个魔数边界重同步。
- **gzip 解压炸弹防护**：`_safe_gzip_decompress` 使用 `zlib.decompressobj(16 + zlib.MAX_WBITS)` 逐成员按剩余预算（`MAX_DECOMPRESSED_LEN + 1`）限长解压，避免恶意压缩帧打爆内存。
- **混合文本逐行兜底**：`iter_text_records_stream` 基于二进制 `fh.readline()` 逐行读取并跟踪精确字节偏移与 1-based 行号，按 `utf-8`（strict）→ `gb18030`（strict）→ `utf-8`（replace）顺序兜底解码并累加 `encoding_fallbacks`。
- **有界内存与非阻塞事件循环**：
  - 高基数去重落盘于 SQLite `dedup_events(job_id, event_id) WITHOUT ROWID` 主键表，配合约 16MB 页缓存，内存不随唯一 `event_id` 总量线性增长。
  - `_SourceBatchReader` 在独立解析线程池（`_parse_executor`）中按 `BATCH_SIZE = 500` 拉取微批，所有 SQLite 读写在单写线程执行器中执行；批间主动 `await asyncio.sleep(0)` 让出事件循环，保持高压下 HTTP 接口响应能力。

## 3. 故障恢复、并发一致与多组件容错降级

- **两阶段原子提交与断点续跑**：`commit_source_batch` 先在 `state_dir/pending_chunks/{job_id}/` 以临时文件写入、`fsync` 并 `os.replace` 原子落盘洁净分片，再在同一 SQLite `BEGIN IMMEDIATE` 事务中完成去重插入、聚合累加、死信入库、`jobs.next_chunk_seq` 原子分配、`clean_chunks` 登记与 `job_sources` 游标更新；随后上传至 ObjectStore 并向 Broker 发布死信，完成后清理本地临时文件。服务强杀重启时，`engine.start()` 自动扫描 `get_unfinished_jobs()`，先冲刷未上传的 `pending` 分片与未发布死信，再从持久化字节/行游标续读，做到零丢失、零重复、零分片序号竞态与账目守恒。
- **幂等提交与并发死信重放保护**：`create_job` 在 SQLite `BEGIN IMMEDIATE` 事务内原子校验 `(tenant_id, idem_key)` 与 `job_id`（即便未传 `job_id` 也不存在并发竞态窗口）；`replay_dlq` 通过作业级 `asyncio.Lock` 串行化并在 SQLite 事务内执行 `UPDATE dlq_records SET replayed=1 ... WHERE dlq_id=? AND replayed=0` 双检，杜绝重复写入对象存储与重复计入汇总。
- **下游未知写入回执容错**：`ComponentClients.objectstore_put_verified` 对所有分片与汇总对象附带确定性 `Idempotency-Key`（`summary.json` 含内容哈希后缀）；遇到超时、`502`、`504` 等未知回执时，通过 `objectstore_get_sha256` 流式读取远端实际内容并比对完整 SHA-256（而非仅比对字节长度），哈希不符则继续退避重试。
- **背压传导**：`POST /api/v1/jobs` 在本地待调度数达到 `queue_capacity` 或向 Broker `jobs` topic 准入发布收到 `429` 时，直接返回 `429` 并透传正整数 `Retry-After` 响应头，拥塞解除后自动恢复 `202`。
- **缓存版本化降级与自愈**：`CacheClient` 采用短超时（`0.25s`）与短期冷却熔断（`0.5s`）。读写缓存键按租户隔离（`job:{tenant_id}:{job_id}`、`summary:{tenant_id}:{job_id}`），且内嵌单调递增 `_v` 版本号：命中时要求 `_v >= min_version`，回填前通过 `version_check` 回调确认版本号未推进，杜绝并发更新下的旧值回填。

## 4. 五条可核验核心工程声明（C1–C5）

- **C1（流式协议解析与边界防御）**：实现位于 `streamforge/parser.py`（`iter_binary_frames_stream`、`iter_binary_frames`、`iter_text_records_stream`、`iter_source_records`、`_safe_gzip_decompress`、`_find_next_magic`、`_trailing_magic_prefix_len`）。同一流内支持 `SFB1` 与 `SFB2` 混合拆帧，透传 `protocol_version`、`tenant_id`、`flags`；对 `SFB2` 严格校验 `version==2`、`1 <= tenant_len <= 64`、UTF-8 与 `TENANT_ID_RE`；gzip 负载通过 `zlib.decompressobj` 限长 `2,097,152` 字节防解压炸弹；流末尾截断半帧及短魔数前缀（`S`/`SF`/`SFB`）计入 `corrupt_frames` 并重同步。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：实现位于 `streamforge/store.py`（`StateStore.commit_source_batch`、`create_job`、`replay_dlq`、`get_unfinished_jobs`）与 `streamforge/engine.py`（`StreamForgeEngine.start`、`_execute_job`、`_flush_pending_chunks`、`_flush_unpublished_dlq`、`replay_dlq`）。去重存储采用 SQLite `dedup_events(job_id, event_id) WITHOUT ROWID` 主键表；分片序号在 `BEGIN IMMEDIATE` 事务内通过 `jobs.next_chunk_seq` 原子分配并绑定 `clean_chunks(job_id, seq)` 与 `pending_chunks` 原子落盘文件；`(tenant_id, idem_key)` 持久化幂等键消除无 `job_id` 并发提交竞态；死信重放结合 `asyncio.Lock` 与 `WHERE dlq_id=? AND replayed=0` 条件更新防竞态。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：实现位于 `streamforge/engine.py`（`_SourceBatchReader`、`_parse_executor`、`_process_single_source`、`submit_job`）、`streamforge/clients.py`（`ComponentClients.broker_publish`、`objectstore_get_sha256`、`objectstore_put_verified`、`cache_get_versioned`、`cache_set_versioned`）与 `streamforge/server.py`（`handle_submit_job`、`handle_health`）。解析与 SQLite I/O 均卸载至线程池，批间主动让出事件循环；本地满载及 Broker `429` 均透传 `429 + Retry-After`；ObjectStore 写入在 `502`/`504`/超时后执行流式 SHA-256 校验（含覆盖写 `summary.json`）；Cache 故障 `0.25s` 快速降级返回 `degraded_cache: true`，恢复后自动自愈，并通过 `_v` 与 `version_check` 防止旧值回填。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：实现位于 `streamforge/store.py`（`StateStore._migrate_schema_sync`、`_resolve_clean_tenant_id`、`check_existing_job_or_idem`、`get_job_owner`、`list_jobs`）、`streamforge/engine.py`（`PRIORITY_RANK`、`asyncio.PriorityQueue`、`check_access`、`_job_cache_key`、`_summary_cache_key`）与 `streamforge/server.py`（`_resolve_tenant_id` 及全部作业接口）。启动时原地执行 `ALTER TABLE` 补齐 `jobs.tenant_id`、`dlq_records.tenant_id` 并将 `idempotency_keys` 平滑迁为 `(tenant_id, idem_key)` 联合主键，历史作业与未完成作业全部归属 `"default"` 并自动接管恢复；跨租户读写/重放/恢复与抢占他人 `job_id` 均返回 `403`，访问缓存前强制校验 `check_access` 杜绝跨租户缓存泄露；待调度队列按 `high (0) > normal (1) > low (2)` 与 FIFO 序号出队。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：实现位于 `cli/sfctl.ts`（`cmdStatus`、`cmdDlqReplay`、`cmdVerify`、`cmdDiagnose`、`streamResponseLines`、`listAllObjects`、`resolveTenant`）。原生支持 Node 24 直接运行且零依赖；`verify` 分页列举对象并通过 `ReadableStream` 逐行流式核验，支持默认全量、`--sample N` 达量即停与 `--full` 重算聚合比对，同时兼容不含 `tenant_id` 的 Stage 1 历史洁净记录；`diagnose` 分页拉取死信并以背压感知方式流式输出 `header`/`device_summary`/`dlq_record`/`anomaly`/`footer` NDJSON；全命令支持 `--tenant` 并携带 `X-Tenant-ID` 请求头，严格映射 `0/2/3/4/5` 退出码。

## 5. 已知权衡与局限性

- **单机 SQLite 写串行化**：当前状态库采用单节点 SQLite WAL + 单写线程，适用于单 Hub 进程高可靠运行；多实例水平扩容时需替换为外部事务数据库与分布式锁。
- **`diagnose` 的对象存储扫描范围**：为避免大作业诊断时全量缓冲对象内容，当前 `diagnose` 主要校验账目守恒、损坏帧、缓存降级状态与 `summary.json` 存在性，完整的洁净分片逐行去重与聚合重算由 `verify --full` 承担。
- **`verify` 高基数去重集合**：`cli/sfctl.ts` 的 `verify` 在全量模式下使用内存 `Set<string>` 检测 `event_id` 重复，超大规模作业可进一步引入外部排序或布隆/磁盘索引。
- **单帧解析与跨租户吞吐公平性**：虽已通过优先级队列与 DLQ 批间让出避免毒丸租户阻塞事件循环，但尚未对单租户施加独立令牌桶配额或每租户独立并发上限。
