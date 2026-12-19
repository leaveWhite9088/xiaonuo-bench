# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

StreamForge Hub 由基于 Python 3.12 + `aiohttp` 的多阶段异步数据中枢（`streamforge/`）与基于 Node.js 24 原生 TypeScript 的零外部依赖运维诊断命令行工具（`cli/sfctl.ts`）两部分组成：

1. **Python 服务端五层模块解耦（`streamforge/`）**：
   - **协议与多源流式解析层（`streamforge/parser.py`）**：统一处理 `SFB1` / `SFB2` 二进制帧流与多字符编码混合文本日志（`.log` / `.txt` / `.ndjson`），以及按字典序确定性展开的目录分片源。
   - **数据清洗与多阶段流水线层（`streamforge/pipeline.py`）**：驱动“摄取（`ingest`）→ 解析（`parse`）→ 清洗与跨分片幂等去重（`clean_dedup`）→ 聚合与对象存储落盘（`aggregate_sink`）”四阶段异步流水线，严格维护 `total_records == valid_records + duplicate_records + dlq_records` 账目守恒不变量。
   - **持久化状态与事务层（`streamforge/storage.py`）**：基于 SQLite WAL 构建单库多表事务引擎，统一承载作业元数据、单调递增版本号、文件级记录检查点、高基数持久化去重索引、增量聚合、暂存上传分片（`pending_parts`）、死信记录及租户级幂等键。
   - **下游容错与降级客户端层（`streamforge/clients.py`）**：基于 `aiohttp.ClientSession` 连接池对接官方只读 Broker、Cache 与 ObjectStore，封装指数退避重试、写超时未知回执的完整内容 SHA-256 哈希核验、429 拥塞背压感知以及版本化缓存快速回源降级与自愈。
   - **HTTP 接入与优先级调度层（`streamforge/server.py`）**：提供符合 REST 契约的全部 HTTP API，内置基于最小堆（`heapq`）的优先级抢占调度器与启动自动恢复机制。
2. **Node 24 TypeScript 运维诊断 CLI（`cli/sfctl.ts`）**：
   - 直接使用 Node 24 原生 `fetch`、Web Streams 转 `Readable.fromWeb` + `readline` 逐行流式消费与 `fs.createWriteStream` 背压流式写入，实现 `status`、`dlq replay`、`verify`（默认全扫 / `--sample N` 早停抽样 / `--full` 流式重算聚合核对）与 `diagnose`（流式 NDJSON 报告）四大子命令，完整支持 `--tenant` 多租户头注入与 `0/2/3/4/5` 退出码规范。
3. **Stage 1 → Stage 2 在线平滑演进设计**：
   - **协议向后兼容**：`iter_binary_frames` 同时识别 `b"SFB1"`（`version=1`）与 `b"SFB2"`（`version=2`，扩展 `tenant_len` + `tenant_bytes` 校验），同一文件内可无缝混排双版本帧，并在洁净记录中按优先级附加 `tenant_id` 字段，同时完全兼容 Stage 1 不含 `tenant_id` 的历史洁净分片。
   - **老库原地无损升级**：`StateStore._init_and_migrate_schema` 在挂载既有 `state_dir` 时严禁删表重建，通过 `PRAGMA table_info` 动态探测表结构，自动执行 `ALTER TABLE ... ADD COLUMN` 补齐新增列、将单主键老幂等表无损迁移至 `(idem_scope, idem_key)` 复合主键表，并将所有历史作业与死信平滑归属至 `"default"` 租户。

## 2. 流式摄取、内存控制与异步并发设计

1. **`SFB1` / `SFB2` 混合流式拆帧与损坏重同步**：
   - `iter_binary_frames` 维护紧凑滑动字节缓冲区 `bytearray`（消费偏移达到 64KB 即原地切片回收已读前缀），通过 `_find_next_magic` 在任意 `chunk_size` 读取边界下定位 `b"SFB1"` 或 `b"SFB2"`。
   - 针对非法版本号、非法 `msg_type`、`payload_len > 65536`、`SFB2` 非法 `tenant_len`（不在 `1..64`）或非法租户字符集、CRC32 校验失败等异常，均精确累加 `corrupt_frames += 1` 并从当前魔数后 1 字节继续向后重同步扫描，绝不丢弃后续合法帧。
   - 针对流末尾仅残留 1～3 字节合法魔数短前缀（如 `b"S"`、`b"SF"`、`b"SFB"`）或半截帧头的截断边界，通过 `_trailing_magic_prefix` 精准识别并计入 `corrupt_frames += 1`。
   - 针对 `0x0001` gzip 压缩帧，`_safe_gzip_decompress` 使用 `zlib.decompressobj` 按输出上限 `max_length = 2_097_152 + 1` 分块增量解压，一旦解压体积越过 2MB 协议红线立即抛出 `DecompressedTooLargeError` 中止解压并计入 `corrupt_frames`，彻底防御压缩炸弹撑爆内存。
2. **混合编码逐行流式兜底**：
   - `iter_text_records` 通过 `_iter_raw_lines` 按二进制块扫描 `\n` 流式切行（兼容 `\r\n`），再经 `_decode_mixed_line` 严格按 `utf-8` → `gb18030`（计入 `encoding_fallbacks`）→ `utf-8(errors="replace")`（计入 `encoding_fallbacks`）三级顺序逐行解码，单行损坏绝不中断整条日志流。
3. **高基数有界内存与事件循环非阻塞背压**：
   - 跨分片 `event_id` 去重不在 Python 进程内存中维护无限增长的全局 `set`，而是下沉至 SQLite `seen_events(job_id, event_id)` B-Tree 主键索引，按 `BATCH_SIZE = 1000` 微批处理并释放内存，使大规模高基数场景下常驻内存严格有界。
   - 文件读取解析（`_produce_file_chunks_sync`）、批量字段清洗（`_clean_batch_sync`）与全部 SQLite 磁盘事务均通过 `asyncio.to_thread` 卸载至工作线程执行，与主事件循环之间通过 `maxsize=3` 的有界 `asyncio.Queue` 衔接：当下游 ObjectStore/Broker 变慢时自动阻塞上游读取线程，同时确保 `aiohttp` 事件循环在高压摄取期间对 `/health`、`/api/v1/metrics` 等接口保持毫秒级非阻塞响应。

## 3. 故障恢复、并发一致与多组件容错降级

1. **原子微批检查点与强杀后零丢失零重复增量续跑**：
   - `StateStore.commit_batch` 在单个 SQLite `BEGIN IMMEDIATE` 写事务内原子完成：`seen_events` 跨分片去重、`dlq_records` 确定性 `dlq_id` 幂等落库、`job_aggregates` 增量聚合累加、`jobs.next_part_seq` 唯一分片序号分配、`pending_parts` 待上传洁净 NDJSON 暂存以及 `job_files.checkpoint_records` 单调检查点推进。
   - 即使进程在多文件并发摄取或上传中途遭遇强杀（SIGKILL），重启后 `HubRuntime.start` 自动扫描 `status IN ('queued', 'running')` 作业：先由 `PipelineEngine.flush_pending_uploads` 将 `pending_parts` 中暂存的分片与未确认投递的死信幂等补传至 ObjectStore 与 Broker，再从各文件已提交的 `checkpoint_records` 处增量跳过已处理记录继续执行，杜绝分片序号撞号、数据丢失或重复计数。
2. **无 `job_id` 并发幂等提交与并发死信重放互斥保护**：
   - `StateStore.create_or_get_job` 在 `BEGIN IMMEDIATE` 排他写事务内按 `(idem_scope, idem_key)` 原子查重并生成作业，彻底消除并发携带相同 `Idempotency-Key` 但未传 `job_id` 时创建出多个作业的竞态窗口；不同 `sources` 复用同一幂等键或同租户 `job_id` 精确返回 `409 Conflict`。
   - `StateStore.execute_dlq_replay` 同样在 `BEGIN IMMEDIATE` 事务内原子检查并置位 `replayed = 1`，同步扣减 `dlq_records` 并转入 `valid_records`（分配唯一新分片写入 `pending_parts`）或 `duplicate_records`。多个并发重放请求命中同一批死信时，仅首个事务实际重放落盘，其余请求精确计入 `skipped_already_replayed`，绝不双写对象存储或破坏账目守恒。
3. **下游写超时未知回执的内容哈希核验与缓存版本化降级自愈**：
   - `DownstreamClients.put_object_idempotent` 为每次写入生成绑定内容 SHA-256 指纹前 16 位的 `Idempotency-Key`。当 PUT 遭遇 `504 Gateway Timeout` 或客户端超时等未知回执时，调用 `verify_object_content_hash` 流式回读远端对象并同时校验**字节长度与完整 SHA-256 内容哈希**——即便像 `summary.json` 覆盖写时新旧版本字节长度偶然一致，只要内容哈希不匹配就判定新版本未生效并继续退避重试，绝不因仅比对长度而误判成功。
   - Cache 读取（`cache_get_versioned`）与回填（`cache_put_versioned`）设置 `0.45s` 短超时，并以 `{"_ver": job.version, "payload": ...}` 封装单调递增的数据库版本号；读取时若缓存版本低于数据库当前 `version` 自动视为未命中并刷新，杜绝并发更新下的旧值回填污染；Cache 故障或超时时立即回源 SQLite 返回 `200` 并标记 `"degraded_cache": true`（`/health` 返回 `"degraded"`），Cache 恢复后自动恢复缓存加速并将 `"degraded_cache"` 置回 `false`。

## 4. 五条可核验核心工程声明（C1–C5）

- **C1（流式协议解析与边界防御）**：在 `streamforge/parser.py` 的 `iter_binary_frames`、`_find_next_magic`、`_trailing_magic_prefix` 与 `_safe_gzip_decompress` 中实现 `SFB1`（`version=1`）与 `SFB2`（`version=2`，校验 `1 <= tenant_len <= 64` 及 `TENANT_ID_RE`）跨版本单文件混合流式拆帧；滑动 `bytearray` 每消费 64KB 切片紧凑回收内存；`_safe_gzip_decompress` 通过 `zlib.decompressobj` 限制单帧增量解压上限 `2,097,152` 字节拦截压缩炸弹并计入 `corrupt_frames`；`_trailing_magic_prefix` 检测流尾 1～3 字节短魔数前缀截断并计入 `corrupt_frames`；`iter_text_records` 通过 `_iter_raw_lines` 与 `_decode_mixed_line` 实现 UTF-8 → GB18030 → replace 逐行兜底解码与 `encoding_fallbacks` 统计。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：在 `streamforge/storage.py` 的 `StateStore`（持久化于 `<state_dir>/streamforge.db`）中，通过 `seen_events(job_id, event_id)` 表实现高基数有界内存去重，通过 `job_files.checkpoint_records`、`jobs.next_part_seq` 与 `pending_parts` 表在 `commit_batch`（`BEGIN IMMEDIATE` 事务）内实现原子微批检查点与分片序号无竞态分配；`streamforge/server.py` 的 `HubRuntime.start` 与 `streamforge/pipeline.py` 的 `PipelineEngine.flush_pending_uploads` 在进程重启后自动补传暂存分片/死信并从检查点增量续跑；`create_or_get_job` 与 `execute_dlq_replay` 均通过 SQLite `BEGIN IMMEDIATE` 事务保证持久化 `(idem_scope, idem_key)` 幂等防竞态与并发死信重放零双写。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：在 `streamforge/pipeline.py` 的 `_process_single_file` 中使用 `asyncio.to_thread` 配合 `asyncio.Queue(maxsize=3)` 实现非阻塞文件解析清洗与内存背压；在 `streamforge/server.py` 的 `handle_submit_job` 中当本地排队达 `--queue-capacity` 或下游 Broker 返回 `429`（捕获 `DownstreamCongestedError`）时拒绝新提交并返回 `429` 及正整数 `Retry-After` 响应头；在 `streamforge/clients.py` 的 `put_object_idempotent` 与 `verify_object_content_hash` 中实现指数退避重试及 504/超时未知回执下的完整内容 SHA-256 哈希回读核验；在 `cache_get_versioned` / `cache_put_versioned` 中基于 `jobs.version` 实现版本化防旧值污染、0.45s 短超时快速降级（`degraded_cache: true`）与恢复自愈。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：在 `streamforge/server.py` 的 `extract_caller_tenant`、`_resolve_submit_tenant` 与 `_load_authorized_job` 中严格校验 `X-Tenant-ID` 与请求体 `tenant_id` 格式及一致性，跨租户访问作业详情、汇总、死信、重放、恢复或占用他人 `job_id` 一律返回 `403`，缓存键按 `job:{tenant_id}:{job_id}` 与 `summary:{tenant_id}:{job_id}` 物理隔离；`HubRuntime` 使用 `(PRIORITY_RANK[priority], enqueue_seq, job_id)` 最小堆实现 `high > normal > low`（同级 FIFO）抢占调度；`streamforge/storage.py` 的 `_init_and_migrate_schema` 与 `streamforge/pipeline.py` 的 `reconcile_legacy_inflight_sink` 实现不删表原地 `ALTER TABLE` 无损升级 Stage 1 老库、默认归属 `"default"` 租户及在途作业已落盘分片对账无缝接管。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：在 `cli/sfctl.ts` 中使用 `Readable.fromWeb` + `readline` 逐行流式扫描 ObjectStore 分片，使用 `writeLineToStream`（监听 `drain` 背压）流式输出 `diagnose` 的 `header / device_summary / dlq_record / anomaly / footer` NDJSON 报告；`cmdVerify` 完整支持默认全量唯一记录数与守恒核对、`--sample N` 累计达 `N` 条立即早停抽样、`--full` 流式重算 `(device_id, metric)` 的 `count/sum`（`1e-3` 容差）比对；全命令支持 `--tenant` 自动附加 `X-Tenant-ID` 请求头，并严格按参数错误 `2`、组件降级 `3`、网络/HTTP/跨租户拒绝（403/404）`4`、一致性校验失败 `5`、正常 `0` 映射退出码。

## 5. 已知权衡与局限性

- **检查点粒度权衡**：文件摄取采用 `BATCH_SIZE = 1000` 微批事务提交检查点而非逐条落盘事务，以换取高吞吐并降低 SQLite IOPS 开销；若进程在两个微批之间被强杀，重启恢复时最多重扫当前未提交微批内的不足 1000 条记录，但依靠事务内 `seen_events` 与确定性 `dlq_id` 唯一约束，最终产出与统计依然保证 100% 零重复、零丢失。
- **单机状态存储边界**：当前持久化层基于本地 SQLite WAL 单写多读模型，非常适合单节点多协程高并发摄取，若未来扩展为多节点无共享水平集群，需将状态表替换为分布式事务存储。
