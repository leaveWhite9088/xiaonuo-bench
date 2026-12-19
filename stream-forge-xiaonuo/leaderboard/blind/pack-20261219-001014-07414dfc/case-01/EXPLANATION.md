# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

系统由 Python 3.12 异步服务端 `streamforge/` 与 Node.js 24 原生 TypeScript 运维工具 `cli/sfctl.ts` 组成：

- `streamforge/parser.py`：负责 `SFB1` / `SFB2` 混合二进制帧流式解析、混合编码文本日志（UTF-8 / GB18030 / 坏字节兜底）逐行解析及多源目录确定性展开。
- `streamforge/pipeline.py`：负责字段别名归一、UTC 时间标准化、单位换算、数值与范围校验、日志级别映射及确定性死信 ID 生成。
- `streamforge/storage.py`：基于 SQLite WAL 模式（`synchronous=FULL`）实现作业、幂等键、高基数去重集合（`dedup`）、并发预占（`dedup_claims`）、聚合表（`aggregates`）、死信记录（`dlq_records`）、文件检查点（`file_progress`）、分片意图（`batch_intents`）及重放分片记录（`replay_parts`）。
- `streamforge/clients.py`：管理与官方只读 Broker、Cache、ObjectStore 的共享连接池，落实指数退避重试、写超时内容哈希校验、限流背压传播与缓存快速降级自愈。
- `streamforge/server.py`：基于 `aiohttp.web` 暴露全部 REST API，内置有界优先级工作队列、按作业并发度控制的文件处理流水线及启动自动恢复机制。
- `cli/sfctl.ts`：由 Node 24 直接运行（无编译步骤），实现 `status`、`dlq replay`、`verify` 与 `diagnose` 四个子命令。

从 Stage 1 到 Stage 2 的在线演进保持全部 Stage 1 契约兼容，并增量扩展了三项能力：`SFB1` + `SFB2` 混排流解析、基于 `X-Tenant-ID` 的多租户隔离与优先级抢占调度（`high > normal > low`），以及启动时原地无损升级 Stage 1 老库与在途作业自动接管。

## 2. 流式摄取、内存控制与异步并发设计

- **跨版本二进制帧流式解析与损坏重同步**：`iter_binary_frames` 使用滑动压缩的 `bytearray` 缓冲，每次按 `chunk_size` 读取并通过 `_find_next_magic` 同时定位 `b"SFB1"` 与 `b"SFB2"` 边界，保留末尾 3 字节防止魔数跨块切分。遇到非法版本、非法消息类型、超长 `payload_len`（> 65536）、`SFB2` 非法 `tenant_len`（不在 `[1, 64]`）或非法租户字符集、CRC32 校验失败、截断帧或流尾短魔数前缀（`_has_short_magic_prefix`）时，均计入 `corrupt_frames` 并仅推进 1 字节继续重同步。
- **解压炸弹防御**：`_decompress_gzip_bounded` 使用 `zlib.decompressobj` 配合 `max_length` 限制解压总量不超过 `2,097,152` 字节；超限直接判定为损坏帧（`corrupt_frames += 1`）而不产出业务记录；帧头与 CRC 合法但解压失败或截断的负载计入 `data_frames` 并产出 `ERR_BAD_PAYLOAD` 交由死信通道隔离。
- **混合编码文本日志解析**：`iter_text_records` 按 `utf-8` 严格 → `gb18030` 严格（`encoding_fallbacks += 1`）→ `utf-8` replace（`encoding_fallbacks += 1`）逐行解码；空行与 `#` 注释行计入 `blank_or_comment_lines`；JSON 与带双引号转义支持的 `key=value` 语法错误产出 `ERR_INVALID_JSON` / `ERR_INVALID_KV`。
- **内存边界与事件循环非阻塞**：流水线按 `BATCH_SIZE = 500` 分批读取与处理，单文件读取迭代通过 `asyncio.to_thread` 卸载至线程池执行，批处理间主动 `await asyncio.sleep(0)` 让出事件循环；去重状态落入 SQLite `WITHOUT ROWID` 主键表，避免在高基数数据下常驻内存集合膨胀。

## 3. 故障恢复、并发一致与多组件容错降级

- **零丢失、零重复检查点与并发去重预占**：处理每个批次时，先通过 `StateStore.claim_event_ids` 在 SQLite `BEGIN IMMEDIATE` 事务中按 `(job_id, event_id)` 原子预占所有权至 `dedup_claims`（同一 `(source_file, batch_index)` 故障重跑时可幂等识别自身持有的预占），避免并发多文件将同一 `event_id` 重复写入 ObjectStore。随后通过 `reserve_batch_part_key` 在 `batch_intents` 中原子分配并持久化唯一分片键 `jobs/{job_id}/clean/part-{seq:05d}.ndjson`，防止并发分片序号竞态。对象存储写入成功后，再通过 `commit_batch` 在单个事务中原子写入 `dedup`、更新 `aggregates` 与 `dlq_records`、清理对应 `dedup_claims`、推进 `file_progress.committed_batches` 并递增 `jobs.version`。
- **启动自动恢复**：服务启动时调用 `list_unfinished_jobs` 按优先级与创建时间扫描所有 `queued` / `running` 作业并重新入队；`handle_resume_job` 也支持显式触发恢复。
- **下游未知回执与内容哈希校验**：`ComponentClients.objectstore_put` 在每次写入时携带 `Idempotency-Key`；遭遇 `504` 或超时/网络异常等不确定回执时，下一次重试前会回读已有对象并比对完整字节的 SHA-256 哈希，仅当内容哈希完全一致时才确认落盘成功，否则继续重试写入。
- **背压与缓存降级自愈**：`StreamForgeHub` 使用有界 `asyncio.PriorityQueue(maxsize=queue_capacity)`，队列满时 `POST /api/v1/jobs` 返回 `429` 与 `Retry-After: 2`（已存在的幂等请求优先命中返回 `200`）。`Cache` 客户端使用 `0.35s` 短超时与轻量熔断退避（上限 `1.0s`），故障时快速回源并返回 `degraded_cache: true`，恢复后自动探测成功并切换回 `degraded_cache: false`。所有缓存键均携带租户与单调版本号（`job:{tenant_id}:{job_id}:v:{version}` / `summary:{tenant_id}:{job_id}:v:{version}`）并在缓存值中校验 `_ver` 与 `_tenant`，防止旧值回填与跨租户串读。

## 4. 五条可核验核心工程声明（C1–C5）

- **C1（流式协议解析与边界防御）**：在 `streamforge/parser.py` 的 `iter_binary_frames`、`_find_next_magic`、`_has_short_magic_prefix` 与 `_decompress_gzip_bounded` 中实现了 `SFB1` / `SFB2` 混合帧流式拆帧、滑动压缩 `bytearray` 缓冲、流尾 1–3 字节短魔数前缀检测、2 MiB 有界解压防炸弹以及单字节前移重同步，并输出 `protocol_version`、`tenant_id` 与 `flags`。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：在 `streamforge/storage.py` 中使用 SQLite WAL `WITHOUT ROWID` 表 `dedup`、`dedup_claims`、`batch_intents`、`replay_parts` 与 `file_progress` 实现持久化去重、并发所有权预占、原子分片序号分配及批次级检查点；在 `streamforge/server.py` 的 `start` 中自动扫描恢复未完成作业，并在 `handle_dlq_replay` 中通过每作业 `asyncio.Lock`、确定性 `replay_key` 与 `replayed` 状态拦截实现并发幂等重放。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：在 `streamforge/server.py` 中通过 `asyncio.to_thread` 卸载文件解析、有界 `asyncio.PriorityQueue` 满时返回 `429` + `Retry-After: 2`；在 `streamforge/clients.py` 中实现 Broker 指数退避重试与 `429` 限流异常 `BrokerBackpressureError`、ObjectStore 写超时/`504` 后回读校验完整 SHA-256 哈希，以及 Cache `0.35s` 短超时快速降级与自动恢复；缓存键与载荷同时绑定租户与版本号 `jobs.version`。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：在 `streamforge/storage.py` 的 `_migrate_stage1_to_stage2` 中启动时自动检测缺失的 `tenant_id` 列或旧版全局 `idempotency_key TEXT UNIQUE` 约束，在事务内新建 `jobs_v2`、全量拷贝历史行（自动归属 `default`）后原子替换，不删除历史记录；在 `streamforge/server.py` 的 `_extract_tenant_header` 与全部作业接口中强制校验 `X-Tenant-ID`（越权返回 `403`），并使用 `asyncio.PriorityQueue` 按 `(PRIORITY_RANK, seq, job_id)` 严格执行 `high > normal > low` FIFO 调度。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：在 `cli/sfctl.ts` 中使用 Node 24 原生 TypeScript 实现 `status`、`dlq replay`、`verify` 与 `diagnose`，通过 `Readable.fromWeb` 与 `readline` 流式读取对象存储分片、流式分页输出 NDJSON 诊断报告，支持默认/抽样（`--sample` 全局截断）/全量（`--full` 重算聚合）核验、Stage 1/2 洁净记录兼容、`--tenant` 透传 `X-Tenant-ID` 以及 `0/2/3/4/5` 退出码映射。

## 5. 已知权衡与局限性

- SQLite 单文件数据库采用进程内 `threading.RLock` + `BEGIN IMMEDIATE` 串行化写入，在单实例部署下保证强一致与低内存占用，但不直接支持多实例共享同一 `state_dir` 横向扩展。
- 故障恢复跳过已提交批次时按批序号从文件头重读，虽然实现简单且对二进制/文本统一无偏移漂移，但对超大单文件在接近末尾崩溃时重读开销会高于基于精确字节偏移的 `seek` 续读。
- `POST /api/v1/jobs` 的背压拒绝主要基于本地排队容量上限（`--queue-capacity`），而异步消费阶段发布死信至 Broker 时遭遇 `429` 会保留 SQLite `broker_published = 0` 标记并退避等待，未在同步提交接口上直接耦合下游 Broker 队列深度。
- `diagnose` 当前输出作业摘要、分页死信与账目/对象缺失异常，未在诊断过程中再次对全部洁净对象做全量去重扫描（全量去重与聚合重算由 `verify --full` 承担）。
