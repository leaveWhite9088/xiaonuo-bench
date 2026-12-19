# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

本系统由 Python 3.12 异步服务端（`streamforge/`）与 Node 24 原生 TypeScript 运维诊断 CLI（`cli/sfctl.ts`）构成，采用清晰分层与职责解耦设计：

- **协议解析层（`streamforge/parser.py`）**：负责 `.sfb` 二进制帧流（`SFB1` / `SFB2`）、混合编码文本日志（`.log` / `.txt` / `.ndjson`）的流式解析、损坏帧重同步以及多源目录字典序确定性展开，并向流水线暴露带字节/行号游标追踪的增量读取生成器。
- **持久化存储层（`streamforge/storage.py`）**：采用“轻量化全局注册库 `hub.db` + 单作业事务外箱库 `jobs/<sha256>.db`”双层 SQLite WAL 架构。`hub.db` 负责作业注册表、多租户归属、状态版本号与 `(tenant_id, idem_key)` 幂等索引；单作业库将文件检查点、高基数去重表（`WITHOUT ROWID`）、增量聚合表、死信表与待上传洁净分片外箱（`pending_parts`）置于同一 SQLite 事务内原子提交，既消除跨作业写锁竞争，又将 `JobStore` 连接数通过 LRU 池（上限 16）与 `cache_size = -2000`、`mmap_size = 0` 严格控界。
- **下游中间件容错客户端（`streamforge/clients.py`）**：封装 Official Broker、Cache、ObjectStore 的 `aiohttp` 异步连接池与独立容错策略（退避重试、写超时哈希核验、缓存快速熔断与后台自愈）。
- **多阶段异步流水线（`streamforge/pipeline.py`）**：串联 `ingest -> parse -> clean_dedup -> aggregate_sink` 四个阶段，使用有界 `asyncio.Queue` 传导背压，并将文件 I/O、解帧、清洗与 SQLite 事务全部卸载至 `ThreadPoolExecutor` 执行。
- **HTTP 服务与调度层（`streamforge/server.py`）**：基于 `aiohttp.web` 实现全部 REST API、`JobScheduler` 优先级堆调度器、在途并发提交协调、租户鉴权与版本化缓存读穿。
- **运维诊断 CLI（`cli/sfctl.ts`）**：零外部依赖，直接由 Node 24 执行，负责 `status`、`dlq replay`、`verify` 与 `diagnose` 的流式核验与流式 NDJSON 报告输出。

**Stage 1 → Stage 2 在线演进设计**：Stage 1 已预留 `schema_meta(schema_version=1)`、优先级最小堆调度框架与单作业隔离库结构。Stage 2 在不清空、不重建老库的前提下，通过 `HubStore._init_and_migrate_schema` 与 `JobStore._init_and_migrate_schema` 原地增量迁移至 `schema_version=2`，扩展 `SFB2` 帧解析、全链路 `X-Tenant-ID` 租户隔离及 CLI `--tenant` 能力，同时 100% 兼容 Stage 1 历史作业、未重放死信、在途断点续传以及不含 `tenant_id` 的历史洁净记录。

---

## 2. 流式摄取、内存控制与异步并发设计

1. **跨版本 `SFB1`/`SFB2` 混合帧流式解析与损坏重同步**：
   - `iter_binary_frames_with_state` 维护滚动 `bytearray` 缓冲与绝对字节偏移 `stream_offset`，当已消费前缀 `pos >= 65536` 时执行 `_compact()` 压缩释放，确保任意大文件与任意 `chunk_size` 下内存占用恒定有界。
   - `_find_next_magic` 在缓冲区同时定位最早出现的 `b"SFB1"` 或 `b"SFB2"` 起点，直接跳过帧间与起始噪声；遇到非法版本、`msg_type`、`tenant_len`（`<1` 或 `>64`）、`payload_len > 65536`、CRC32 失败或流尾截断时计入 `corrupt_frames` 并按字节步进重同步（对 CRC32 通过但 `tenant_bytes` 非法或 gzip 解压超限的完整帧则按已确认帧尾 `frame_end_pos` 跳过，避免负载内字面魔数引起重复计数）。
   - 流尾残留短魔数前缀（`b"S"`、`b"SF"`、`b"SFB"`）由 `_trailing_magic_prefix_len` 精确识别并借助 `in_eof_truncation_resync` 标记避免对已计数的截断半帧二次误计。
   - `_bounded_gzip_decompress` 按 64 KiB 分块流式解压并强制校验 `MAX_DECOMPRESSED_LEN = 2,097,152`，在内存膨胀前截断解压炸弹。
2. **混合编码文本日志逐行兜底**：
   - `iter_text_records_with_state` 通过 `fh.readline()` 逐行读取并追踪精确字节偏移与 1-based 行号，首行剥离 UTF-8 BOM，空行与 `#` 注释行计入 `blank_or_comment_lines` 后跳过；依次尝试 `utf-8` 严格解码 → `gb18030` 严格解码 → `utf-8(errors="replace")` 兜底并累加 `encoding_fallbacks`。
3. **高基数内存边界与非阻塞异步并发**：
   - `seen_events` 与 `aggregates` 均落地为单作业 SQLite `WITHOUT ROWID` 表，并配置 `PRAGMA cache_size = -2000`（单库缓存上限约 2 MB）、`PRAGMA mmap_size = 0`，避免高基数 `event_id` 驻留 Python 堆内存。
   - `PipelineEngine.run_job` 使用 `parsed_q` 与 `sink_q`（容量 `max(4, effective_conc * 2)`）解耦四阶段并形成自然背压；全部同步 I/O 与 SQLite 事务经 `ThreadPoolExecutor` 卸载，保证高负载期间 `aiohttp` 事件循环对 `/health` 等控制面接口保持毫秒级响应。

---

## 3. 故障恢复、并发一致与多组件容错降级

1. **强杀增量续传与事务性外箱（Transactional Outbox）**：
   - 每次批次提交在 `JobStore.commit_batch` 的单个 `BEGIN IMMEDIATE ... COMMIT` 事务内原子完成：`seen_events` 批内+跨批去重、`aggregates` 增量 upsert、分配单调 `next_part_seq` 并将压缩后的洁净分片写入 `pending_parts`、写入确定性 `dlq_id` 死信（`broker_published=0`）、推进 `file_checkpoints(byte_offset, line_no, done)` 及更新 `job_meta` 计数。
   - 进程强杀重启后，`StreamForgeApp.on_startup` 自动扫描 `list_unfinished_jobs()` 并重新入队；`PipelineEngine.run_job` 首先将 `pending_parts` 补传至 ObjectStore、将 `broker_published=0` 死信补发至 Broker，再从各未完成文件保存的 `byte_offset`/`line_no` 直接 `seek` 增量续跑，实现零丢失、零重复、零分片序号竞态与账目恒等守恒。
2. **并发提交幂等与并发死信重放保护**：
   - `handle_create_job` 结合内存态在途协调槽 `_inflight_submits`（按 `idem:{tenant_id}:{idem_key}` 与全局 `job:{job_id}` 互斥等待）以及 `hub.db` 的 `BEGIN IMMEDIATE` 原子写入 `create_job_atomic`，即使高并发提交未传 `job_id` 的同幂等键请求，也能保证只创建唯一作业。
   - `PipelineEngine.replay_dlq` 通过按 `job_id` 划分的 `asyncio.Lock`（`_get_replay_lock`）严格串行化同一作业的并发重放请求，并在 `JobStore.apply_dlq_replay` 事务内原子检查 `replayed` 标志、去重 `seen_events`、写入重放外箱分片并同步扣减 `dlq_records` 与更新 `aggregates`，完成后刷新 ObjectStore 中的 `summary.json`。
3. **下游未知回执校验、背压传导与缓存降级自愈**：
   - `ObjectStoreClient.put_object` 使用绑定内容 SHA-256 的 `Idempotency-Key`（确保覆盖写 `summary.json` 时不被旧键误去重）；遇到 `504`、超时或连接中断等未知回执时，调用 `verify_object_sha256` 流式 `GET` 远端对象并校验完整 SHA-256 哈希，杜绝“覆盖写后字节长度相同却仍为旧内容”的误判。
   - `handle_create_job` 在本地队列（含 `_reserved_slots` 预留槽位）触及 `queue_capacity` 或 `BrokerClient.publish(..., propagate_429=True)` 收到 Broker `429` 时，立即返回 `429` 及正整数 `Retry-After` 头；拥塞解除后自动恢复接收。
   - `CacheClient` 采用短超时（总超时 `0.35s`、连接 `0.2s`）与快速熔断（`0.4s` 冷却），配合版本化+租户隔离键（`sf:t:{tenant_id}:job:{job_id}:v{ver}` / `sf:t:{tenant_id}:summary:{job_id}:v{ver}`）防止旧值回填与跨租户命中；`/health` 实时探测并刷新熔断态，后台 `_cache_healer_loop` 每 `0.35s` 探测恢复，实现毫秒级降级回源与恢复自动自愈。

---

## 4. 五条可核验核心工程声明（C1–C5）

- **C1（流式协议解析与边界防御）**：在 `streamforge/parser.py` 中，`iter_binary_frames` / `iter_binary_frames_with_state` 通过 `HEADER_STRUCT = struct.Struct(">4sBBHHII")` 与 `_find_next_magic` 同流兼容解析 `SFB1`（`version=1`）与 `SFB2`（`version=2`，解析 `1..64` 字节 UTF-8 `tenant_id` 并以 `TENANT_ID_RE` 校验），产出 `protocol_version`、`tenant_id`、`flags`；通过 `_compact()` 滚动压缩 `bytearray` 维持恒定内存，通过 `_trailing_magic_prefix_len` 与 `in_eof_truncation_resync` 精准计数流尾短魔数前缀且防截断帧重同步双计，通过 `_bounded_gzip_decompress` 按 64 KiB 分块限制解压上限 `2,097,152` 字节；`iter_text_records_with_state` 实现 `utf-8 -> gb18030 -> utf-8(replace)` 逐行兜底解码与 `parse_kv_line` 引号转义解析。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：在 `streamforge/storage.py` 与 `streamforge/pipeline.py` 中，单作业 SQLite 库 `jobs/<sha256>.db`（WAL 模式、`cache_size=-2000`、`mmap_size=0`）通过 `JobStore.commit_batch` 在单事务内原子提交 `seen_events WITHOUT ROWID` 去重、`aggregates` 增量汇总、`file_checkpoints(byte_offset, line_no, done)`、`dlq_records`、单调 `next_part_seq` 分配与 `pending_parts` 外箱；`StreamForgeApp.on_startup` 调用 `HubStore.list_unfinished_jobs` 自动恢复未完成作业并先补传外箱再 `seek` 增量续跑；`handle_create_job` 结合 `_inflight_submits` 与 `HubStore.create_job_atomic` 消除无 `job_id` 同幂等键并发竞态；`PipelineEngine.replay_dlq` 通过 `_get_replay_lock(job_id)` 与 `JobStore.apply_dlq_replay` 串行原子执行幂等死信重放并同步更新对象存储 `summary.json`。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：在 `streamforge/server.py`、`streamforge/pipeline.py` 与 `streamforge/clients.py` 中，全部文件读取、解析、清洗与 SQLite 事务经 `ThreadPoolExecutor` 离环执行，四阶段流水线由有界 `parsed_q` / `sink_q` 限流；`handle_create_job` 结合 `scheduler.queue_depth + _reserved_slots >= queue_capacity` 与 `BrokerClient.publish(..., propagate_429=True)` 传导 `429` + 正整数 `Retry-After`；`ObjectStoreClient.put_object` 采用内容 SHA-256 绑定幂等键并在 `504`/超时后调用 `verify_object_sha256` 流式全量校验 SHA-256；`CacheClient` 以 `0.35s` 短超时、`0.4s` 熔断、版本化租户键（`sf:t:{tenant}:...:v{ver}`）与 `_cache_healer_loop` 实现防旧值回填、快速降级（`degraded_cache: true`）与恢复自愈。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：在 `streamforge/server.py` 与 `streamforge/storage.py` 中，`_extract_header_tenant` 与 `handle_create_job` 校验 `X-Tenant-ID` 及请求体 `tenant_id` 格式与一致性；`_authorize_job` 在读取缓存或作业数据前强制校验租户归属（跨租户返回 `403`，不存在返回 `404`），`list_jobs` 严格按 `tenant_id` 过滤，`idempotency_keys` 以 `(tenant_id, idem_key)` 复合主键隔离且禁止跨租户抢占 `job_id`；`JobScheduler` 使用 `(priority_rank, seq, job_id)` 最小堆严格落实 `high > normal > low` 抢占与同级 FIFO；`HubStore._init_and_migrate_schema` 与 `JobStore._init_and_migrate_schema` 在不删老表的前提下自动原地升级 Stage 1 `hub.db`（补齐 `jobs.tenant_id DEFAULT 'default'`、无损重建 `idempotency_keys` 复合主键）与 `jobs/<hash>.db`（补齐 `dlq_records.tenant_id`）并自动接管 Stage 1 在途未完成作业。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：`cli/sfctl.ts` 仅使用 Node 24 内置模块与可擦除 TypeScript 语法实现 `status`、`dlq replay`、`verify` 与 `diagnose`；通过 `parseTenantOption` 校验 `--tenant`（默认 `default`）并在全部 Hub 请求附带 `X-Tenant-ID`（跨租户 `403`/`404` 统一退出码 `4`）；`listAllObjects` 分页列举洁净分片，`streamObjectLines` 通过 `Readable.fromWeb` + `readline` 逐行流式核验（支持默认全分片计数、`--sample N` 达量即停早退、`--full` 聚合 `1e-3` 容差比对，且兼容 Stage 1 无 `tenant_id` 与 Stage 2 含 `tenant_id` 记录）；`cmdDiagnose` 分页拉取 DLQ 并经 `writeLine` 感知 `drain` 背压流式输出 `header -> device_summary -> dlq_record -> anomaly -> footer` NDJSON；全链路严格映射退出码 `0/2/3/4/5`。

---

## 5. 已知权衡与局限性

1. **单机 SQLite 持久化边界**：去重与状态存储基于本地 `state_dir` 的单作业 SQLite WAL 文件，满足单节点高基数低内存与进程强杀一致性需求，但不支持多 Hub 节点共享同一 `state_dir` 的跨进程水平多活写入。
2. **CLI `verify` 去重内存模型**：`cli/sfctl.ts` 在无 `--sample` 的全量核验模式下使用进程内 `Set<string>` 检测落盘分片内是否存在重复 `event_id`，对数十万至百万级记录可稳定运行，若面对千万级以上超大单作业则建议结合 `--sample` 抽样核验或外存排序去重。
3. **重放并发锁作用域**：`PipelineEngine._replay_locks` 为单进程内存锁字典，在单 Hub 实例场景下彻底消除同作业并发重放竞态，并随历史作业 ID 轻微驻留轻量锁对象。
