# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

StreamForge Hub 由 Python 异步服务端（`streamforge/`）与 Node 24 原生 TypeScript 运维诊断 CLI（`cli/sfctl.ts`）构成，采用清晰的四层职责划分：

- **`streamforge/parser.py`**：流式协议解析层，负责 `SFB1`/`SFB2` 二进制帧拆解与重同步、受限 gzip 解压、混合编码（UTF-8 → GB18030 → UTF-8 替换）文本逐行解析，以及按路径字典序确定性展开多源目录。
- **`streamforge/storage.py`**：持久化存储层，采用 `HubStore`（全局 `hub.db`）与按作业隔离的 `JobStore`（`jobs/<sha256(job_id)>.db`）双库架构，全部启用 SQLite `WAL`、`synchronous=NORMAL`、有界 `cache_size` 及 `mmap_size=0`。
- **`streamforge/clients.py`**：异步下游中间件适配层，封装官方只读 `BrokerClient`、`CacheClient`（短超时、快速熔断降级自愈与版本围栏）与 `ObjectStoreClient`（内容派生幂等键、退避重试与未知回执全文 SHA-256 校验）。
- **`streamforge/pipeline.py` 与 `streamforge/server.py`**：流水线调度与 `aiohttp` HTTP 服务层，负责字段清洗与单位换算、有界批量执行器卸载、优先级队列调度、多租户越权拦截、死信幂等重放与自动故障恢复。
- **`cli/sfctl.ts`**：零构建依赖的 Node 24 原生 TypeScript 命令行工具，提供 `status`、`dlq replay`、`verify` 与 `diagnose` 子命令，严格落实 `0/2/3/4/5` 退出码规范与 `--tenant` 租户透传。

**Stage 1 → Stage 2 在线平滑演进**：
1. 协议层在原有 `FRAME_DECODERS` 分发表中增量注册 `MAGIC_SFB2`（`version=2`），与 `SFB1`（`version=1`）共享统一流式拆帧循环与重同步逻辑，同时产出 `protocol_version`、`tenant_id` 与 `flags` 元数据。
2. 存储层在 `HubStore._init_schema()` 中通过 `PRAGMA table_info` 自动检测 Stage 1 老库结构：在不删库、不清空历史数据的前提下原地执行 `ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'`，并将 `idempotency_keys` 原子迁表升级为 `(tenant_id, idem_key)` 联合主键，历史作业、幂等键与未完成在途任务自动归属 `"default"` 租户；`JobStore` 保留原有全部表结构并增量写入 `schema_version='2'` 与 `tenant_id` 元键。
3. 调度与接口层将作业队列升级为 `asyncio.PriorityQueue`（`high` > `normal` > `low`、同级按单调序号先来先服务），并在全部作业接口与缓存键中加入租户边界校验。

## 2. 流式摄取、内存控制与异步并发设计

- **跨版本混排拆帧与损坏重同步**：`iter_binary_frames_with_pos` 使用 `bytearray` 滑动缓冲并按 `chunk_size` 增量读取，同时通过 `_find_next_magic` 定位最近的 `b"SFB1"` 或 `b"SFB2"` 魔数。遇到非法 `version`、`msg_type`、`tenant_len`（`SFB2` 须在 `1..64` 且 UTF-8 字符集匹配 `TENANT_ID_RE.fullmatch`）、`payload_len > 65536`、CRC32 校验失败时，计入 `corrupt_frames` 并仅前进 1 字节继续搜索下一帧边界，防止坏帧内嵌合法帧被跳过；流尾遇到截断半帧或短魔数前缀（`_has_trailing_magic_prefix` 检查 `S`/`SF`/`SFB`，同时避免误判普通结尾字符 `S`）亦计入 `corrupt_frames`。
- **受限解压防压缩炸弹**：`_safe_gzip_decompress` 使用 `zlib.decompressobj(16 + zlib.MAX_WBITS)` 配合动态 `allowed = max_bytes - len(out) + 1` 分步解压，一旦解压结果超过 `2,097,152` 字节立即抛出 `_DecompressLimitExceeded`，由上层计入 `corrupt_frames` 且不产出业务记录、不计入 `total_frames`/`data_frames`。
- **混合编码逐行兜底**：`iter_text_records_with_pos` 以二进制行流方式逐行读取，先跳过空行及 `#` 注释行，再严格按 `UTF-8` → `GB18030`（`encoding_fallbacks += 1`）→ `UTF-8 (errors="replace")`（`encoding_fallbacks += 1`）顺序解码，行解析失败输出 `ERR_INVALID_JSON` / `ERR_INVALID_KV` 交由下游进入 DLQ。
- **高基数内存边界控制**：已消费字节在缓冲超过阈值时及时切片回收，稳态下解析缓冲仅保留不超过单帧上限加读取块大小的字节数；批处理固定按 `BATCH_RECORDS = 500` 提交；全局去重集合落入每作业独立 SQLite 的 `seen_events(event_id PRIMARY KEY) WITHOUT ROWID` 表中（`cache_size=-4096`、`mmap_size=0`），不在 Python 堆内持有全量 `event_id`；分片上传确认后即置空 `shards.payload_blob = NULL`。
- **事件循环非阻塞与背压**：所有文件读取、解压、清洗与 SQLite 事务均通过 `PipelineEngine.executor`（有界 `ThreadPoolExecutor`）卸载至工作线程执行，`aiohttp` 事件循环保持非阻塞响应 `/health`、`/api/v1/metrics` 与查询接口。当排队作业数达到 `--queue-capacity` 或官方 Broker 返回 `429` 时，`POST /api/v1/jobs` 立即拒绝新提交并返回 `429` 与正整数 `Retry-After`；对下游 Broker 瞬时 `503` 或不可达返回 `503` 与 `Retry-After: 1`。

## 3. 故障恢复、并发一致与多组件容错降级

- **原子断点与分片 Outbox 强杀续传**：`_FileBatchReader.read_and_commit_batch` 与 `JobStore.commit_file_batch` 在单个 `BEGIN IMMEDIATE` 事务中同步提交去重表插入（`INSERT OR IGNORE INTO seen_events`）、洁净分片 Outbox（`shards` 表使用 `INTEGER PRIMARY KEY AUTOINCREMENT` 无竞态分配 `shard_seq`）、死信入库、聚合增量更新、文件精确字节/行号断点以及分文件统计快照。`sync_job_counters` 在写入 `hub.db` 前从 `JobStore` 重新汇总最新计数，避免多文件并发写回时计数短暂回退。进程被强杀重启后，`PipelineEngine.start()` 自动扫描 `hub.db` 中 `status IN ('queued','running') OR summary_dirty = 1` 的作业，优先补传未确认分片并从精确字节/行号断点增量续跑，直至全部洁净分片与 `summary.json` 确认上传后才置为 `completed`。
- **幂等提交与并发死信重放保护**：`HubStore` 将 `(tenant_id, idem_key)` 持久化于 `idempotency_keys`，配合每键 `asyncio.Lock` 与 SQLite `BEGIN IMMEDIATE` 处理并发重复提交与冲突拒绝（`409`/`403`）。`handle_dlq_replay` 使用每作业 `asyncio.Lock` 与 `JobStore.replay_dlq` 的 `BEGIN IMMEDIATE` 事务串行化并发重放请求：仅处理 `replayed = 0` 记录，已修复记录计数入 `skipped_already_replayed`；新修复且不在 `seen_events` 中的记录原子写入新分片、更新聚合与计数器（`valid_records + 1, dlq_records - 1`）并标记 `summary_dirty = 1`，保证账目守恒与零重复落盘。
- **下游未知回执校验与内容派生幂等键**：`ObjectStoreClient.put_object_verified` 使用内容派生的幂等键（含对象内容 SHA-256 前缀），遇到 `502`/`504`/超时/断连等未知回执结果时，不依赖 `HEAD` 长度比对，而是调用 `_verify_remote_sha256` 流式 `GET` 回读对象并比对全文 SHA-256，防止 `summary.json` 覆盖写时同长度旧版本被误判为成功。
- **缓存版本围栏与快速降级自愈**：`CacheClient` 采用 `0.35s` 短超时与 `0.30s` 短熔断冷却，故障期间快速回源 DB 并准确返回 `degraded_cache: true`（`/health` 返回 `status: "degraded"`、`components.cache: "down"` 且直接探测 Cache 以在恢复后立即重置熔断器）。缓存值携带 `{"_ver": state_version, "data": ...}`，写入与失效均通过每键 `asyncio.Lock` 串行化并校验 `_expected_ver` 与 `min_version`，彻底阻止并发旧值回填与跨重启脏读。

## 4. 五条可核验核心工程声明（C1–C5，评委将逐条对照源码核实）

- **C1（流式协议解析与边界防御）**：在 `streamforge/parser.py` 中，通过 `FRAME_DECODERS` 注册 `_decode_sfb1_at` 与 `_decode_sfb2_at` 统一解析 `SFB1`/`SFB2` 混合流（`iter_binary_frames_with_pos` / `iter_binary_frames`）；使用 `_find_next_magic` 按 1 字节步进重同步损坏帧头、非法 `tenant_len`/租户字符集（`TENANT_ID_RE.fullmatch`）及 CRC32 错误；通过 `_safe_gzip_decompress` 动态限长（`2,097,152` 字节）防御压缩炸弹并计入 `corrupt_frames`；通过 `_has_trailing_magic_prefix` 识别流尾截断短魔数前缀 `S`/`SF`/`SFB`；通过 `iter_text_records_with_pos` 实现 UTF-8 → GB18030 → UTF-8 替换逐行兜底解码与统计。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：在 `streamforge/storage.py` 与 `streamforge/pipeline.py` 中，使用每作业独立 SQLite 库内的 `seen_events(event_id PRIMARY KEY) WITHOUT ROWID` 实现高基数磁盘化去重（`cache_size=-4096`、`mmap_size=0`）；`JobStore.commit_file_batch` 在单个 `BEGIN IMMEDIATE` 事务中原子写入去重键、自增序号分片 Outbox（`shards`）、死信、聚合与精确字节/行号断点，`PipelineEngine.start()` 自动扫描并恢复未完成与 `summary_dirty=1` 作业；`HubStore.create_job` 持久化 `(tenant_id, idem_key)` 幂等记录，`handle_dlq_replay` 叠加每作业 `asyncio.Lock` 与 `JobStore.replay_dlq` 事务原子性防止并发重放重复落盘。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：在 `streamforge/pipeline.py` 与 `streamforge/server.py` 中，将解析、清洗与 SQLite 读写全部卸载至 `PipelineEngine.executor` 线程池；`handle_create_job` 对本地满队（`is_queue_full()`）与 Broker `429` 返回 `429` + 正整数 `Retry-After`（瞬时不可达返回 `503` + `Retry-After: 1`）；在 `streamforge/clients.py` 中，`ObjectStoreClient.put_object_verified` 以内容派生幂等键和 `_verify_remote_sha256` 全文 SHA-256 回读校验处理 `502`/`504`/超时未知回执，`CacheClient` 通过 `0.35s` 短超时、`0.30s` 熔断、`/health` 直探重置以及每键锁 + `_ver`/`_expected_ver` 版本围栏实现快速降级自愈与防旧值回填。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：在 `streamforge/server.py` 中，`_extract_header_tenant` 校验 `X-Tenant-ID` 与请求体 `tenant_id` 一致性及正则合法性，`_check_job_access` 在读取缓存前校验 `owner_tenant == caller_tenant`（越权返回 `403`）且缓存键按 `sf:t:{tenant_id}:...` 隔离，`handle_list_jobs` 严格按租户过滤；在 `streamforge/pipeline.py` 中，`PipelineEngine` 使用 `asyncio.PriorityQueue`（`high=0 < normal=1 < low=2`）结合单调序号实现优先级抢占与同级 FIFO，并在 `publish_pending_dlq` 中有界并发发布且对 sustained 限流/故障快速退出交由后台 sweeper 补发以避免毒丸租户阻塞正常租户；在 `streamforge/storage.py` 中，`HubStore._init_schema` 自动对 Stage 1 老库执行原地 `ALTER TABLE jobs ADD COLUMN tenant_id` 及 `idempotency_keys` 原子迁表，无损接管历史已完成作业与在途作业。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：在 `cli/sfctl.ts` 中，仅依赖 Node 24 原生 TS 执行（无构建步骤与外部 npm 依赖），实现 `status`、`dlq replay`、`verify` 与 `diagnose`；`streamScanCleanObjects` 通过 Web `ReadableStream` 分块读取与 `TextDecoder(..., { stream: true })` 逐行流式解析洁净分片，兼容不含 `tenant_id` 的 Stage 1 历史记录与含 `tenant_id` 的 Stage 2 记录，在 `--sample N` 模式下于全局累计达到 `N` 条时立即取消流并停止拉取后续对象，在 `--full` 模式下流式重算并校验各 `(device_id, metric)` 聚合；`cmdDiagnose` 分页流式拉取 DLQ 并以背压 `drain` 写流顺序输出 `header`/`device_summary`/`dlq_record`/`anomaly`/`footer`；全命令支持 `--tenant`（默认 `"default"`）透传 `X-Tenant-ID`，严格落实 `0/2/3/4/5` 退出码（含越权 `403`/`404` 映射为 `4`）。

## 5. 已知权衡与局限性

- **CLI 端去重内存开销**：`cli/sfctl.ts` 的 `streamScanCleanObjects` 虽然按流逐行读取分片并流式输出，但在默认/`--full` 全量校验与 `diagnose` 扫描时仍使用进程内 `Set<string>` 记录已见 `event_id`；在极高基数（千万级以上）下 CLI 自身内存会随唯一 ID 数线性增长，如需超大规模核验需引入外部排序或本地临时索引。
- **Broker `dlq` 与后台补发**：为避免单一毒丸租户在 Broker 持续 `429`/`503` 时长期占用作业工作槽位，`_run_job` 在 `publish_pending_dlq` 中采用 `fail_fast=True`（最多 2 次快速重试），未成功投递的 DLQ 条目保留 `broker_published=0` 并交由 `_recovery_sweeper_loop` 周期性补发，因此在 Broker 持续故障期间作业可能先进入 `completed`，Broker 侧 DLQ 条目会随 Broker 恢复后最终补齐。
- **单机 SQLite 状态存储与吞吐边界**：每作业独立 SQLite（WAL）可消除跨作业写锁争用并保障强杀原子恢复，但单机多租户超大规模分布式部署仍受本地磁盘 IO 与单进程事件循环容量限制，且未包含自动 `VACUUM` 回收长期累积的空闲页。
