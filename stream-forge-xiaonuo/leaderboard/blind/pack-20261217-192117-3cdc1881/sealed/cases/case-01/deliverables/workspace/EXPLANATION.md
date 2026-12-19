# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

系统分为 Python 异步服务端 `streamforge/`（基于 `aiohttp` 与 SQLite WAL 持久化）和 Node 24 原生 TypeScript 运维诊断工具 `cli/sfctl.ts` 两部分：

- `streamforge/parser.py`：负责 `SFB1`/`SFB2` 混合二进制帧流、混合编码文本日志（`.log`/`.txt`/`.ndjson`）的流式解析、目录确定性展开与损坏重同步。
- `streamforge/storage.py`：基于单连接 WAL 模式 SQLite 封装版本化持久化存储（`schema_meta` 管理 `SCHEMA_VERSION = 2`），承载作业元数据、源文件进度检查点、高基数有界内存去重表、增量聚合、死信队列、待上传分片字节与持久化幂等键。
- `streamforge/clients.py`：封装对官方只读 Broker、Cache 与 ObjectStore 三大组件的异步 HTTP 连接池、退避重试、写超时未知回执 SHA-256 核验与 Cache 短超时熔断降级。
- `streamforge/pipeline.py`：实现字段与单位清洗规则、受控并发的多源分片异步执行器、事务化检查点提交、异步对象落盘/死信发布以及进程重启后的增量恢复。
- `streamforge/server.py`：基于 `aiohttp.web` 暴露完整 HTTP 接口、统一结构化错误中间件、多租户鉴权与缓存隔离、优先级队列与槽位预留背压。
- `cli/sfctl.ts`：零编译、零第三方依赖的 Node 24 TypeScript CLI，提供 `status`、`dlq replay`、`verify` 与 `diagnose` 四个子命令，统一映射 `0/2/3/4/5` 退出码。

**Stage 1 → Stage 2 平滑演进**：Stage 1 以单租户 `SCHEMA_VERSION = 1` 归档核心基座；Stage 2 在不删库、不清空表数据、不回退既有契约的前提下：
1. 在 `parser.py` 扩展支持 `SFB2`（魔数 `b"SFB2"`、`version=2`、`tenant_len`、`tenant_bytes` 与 `0x0002` 标志位），允许同一文件内交替混排 `SFB1` 与 `SFB2`，并产出 `protocol_version`、`tenant_id` 与 `flags`。
2. 在 `storage.py` 增加幂等的 `_apply_v2_migration()`，原地为 `jobs` 补齐 `tenant_id DEFAULT 'default'` 与租户索引、无损将 `idempotency_keys` 迁移为 `(tenant_id, idempotency_key)` 复合主键、为 `dlq_entries` 补齐 `frame_tenant_id`。
3. 在 `server.py` 对所有作业接口强制执行租户归属校验（接触缓存前鉴权）并使用租户隔离的版本化缓存键；在 `pipeline.py` 落盘洁净记录时附带 `tenant_id`（`SFB2` 优先帧头，`SFB1`/文本若含合法 `tenant_id` 则沿用，否则取所属作业 `tenant_id`）。
4. 在 `cli/sfctl.ts` 为全部子命令扩展 `--tenant` 并透传 `X-Tenant-ID` 请求头，同时兼容核验不含 `tenant_id` 的 Stage 1 历史洁净记录与含 `tenant_id` 的 Stage 2 洁净记录。

## 2. 流式摄取、内存控制与异步并发设计

- **混合二进制帧解析与边界防御**：`streamforge/parser.py` 中的 `_iter_binary_frames_cursor()` 复用 `HEADER_STRUCT = struct.Struct(">4sBBHHII")`，通过 `_find_next_magic()` 定位最早出现的 `b"SFB1"` 或 `b"SFB2"` 魔数。对非法版本号、非法 `msg_type`、`tenant_len` 越界（不在 `1..64`）、`payload_len > 65536`、CRC32 校验失败、`tenant_bytes` 非合法 UTF-8 或不匹配 `^[A-Za-z0-9._-]{1,64}$`、解压超限以及 EOF 截断半帧/短魔数前缀（`_has_trailing_magic_prefix()` 检查残尾 `S`/`SF`/`SFB`），一律计入 `corrupt_frames` 并从 `pos + 4`（或残余字节中的下一魔数）重新同步，避免错误长度字段吞没后续合法帧。
- **防解压炸弹**：`_decompress_gzip_limited()` 使用 `zlib.decompressobj(16 + zlib.MAX_WBITS)` 流式解压（支持多 member gzip），按 `MAX_DECOMPRESSED_LEN = 2_097_152` 严格限制输出上限，超过上限立即中止并计入 `corrupt_frames`；合法帧但 gzip 损坏、非 UTF-8 或 JSON/KV 语法错误则产出 `parse_error` 进入死信通道。
- **混合编码文本日志**：`_iter_text_records_cursor()` 逐行读取原始字节，按 `utf-8` 严格解码 → `gb18030` 严格解码 → `utf-8` `errors="replace"` 顺序兜底，后两种情况累加 `encoding_fallbacks`；跳过空行和 `#` 注释行并计入 `blank_or_comment_lines`；支持 JSON 对象与带引号/转义的 `key=value` 解析（`parse_kv_line()`）。
- **有界内存与高基数去重**：解析缓冲区消费后通过 `del buf[:pos]` 及时回收；流水线按每批最多 `1000` 条记录或 `256 KiB` 切分提交；SQLite 设置 `cache_size = -8192`（页缓存上限 8 MiB）、`mmap_size = 0`、`temp_store = FILE`，且 `seen_events` 与 `dlq_entries` 使用 `WITHOUT ROWID` 主键表，不在 Python 进程内存中保留全量 `event_id` 集合。
- **非阻塞事件循环与背压传导**：文件打开/解析/解压在 `parse_pool` 线程池执行，SQLite 事务在单线程 `db_pool` 顺序执行，避免阻塞 `aiohttp` 事件循环。作业提交在预检幂等后先在 `_queue_cond` 下通过 `_reserved_slots` 预留本地队列槽位（满队立即返回 `429` + `Retry-After: 1`），再向 Broker 提交轻量事件探测下游限流拥塞（下游 `429`/`503` 立即透传并附带正整数 `Retry-After`）。

## 3. 故障恢复、并发一致与多组件容错降级

- **原子检查点与强杀增量续传**：SQLite 开启 `PRAGMA journal_mode = WAL` 与 `PRAGMA synchronous = FULL`。`_SourceBatchReader` 与 `_iter_binary_frames_cursor` / `_iter_text_records_cursor` 联动产出精确安全字节偏移（文本同时记录 1-based `line_offset`）。`HubStorage.commit_source_batch()` 在单个 `BEGIN IMMEDIATE` 事务内原子完成：`seen_events` 去重、`aggregates` 增量聚合、`dlq_entries` 持久化（带 `broker_published = 0`）、从 `jobs.next_part_seq` 原子分配唯一分片号（消除多分片并发序号竞态）、写入 `clean_parts(status='pending')` 与 `pending_blobs`、推进 `job_sources` 偏移、累加作业统计与递增 `rev`（并置 `summary_dirty = 1`）。分片上传确认后才将 `clean_parts` 标记为 `uploaded` 并删除 `pending_blobs`。服务重启或调用 `POST /api/v1/jobs/{job_id}/resume` 时，自动补刷遗留 `pending_blobs`、未发布 DLQ 和脏 `summary.json`，并从 `job_sources` 偏移处增量续跑未完成文件。
- **幂等提交与并发死信重放保护**：`idempotency_keys` 持久化 `(tenant_id, idempotency_key)` 复合主键并在 `BEGIN IMMEDIATE` 中原子建单，确保并发同键请求（即便未指定 `job_id`）只创建唯一作业。`handle_replay_dlq()` 通过每作业 `asyncio.Lock`（`_get_replay_lock()`）与 `replay_dlq_atomic()` 的 `BEGIN IMMEDIATE` 事务双重串行化，已修复条目跳过并计入 `skipped_already_replayed`，修复后与 `seen_events` 碰撞则计入 `duplicate_records`，始终保持账目守恒。
- **下游未知写回执与退避重试**：`objectstore_put_bytes()` 使用包含内容摘要的幂等键 `put:{bucket}:{object_key}:{sha256}`（防止覆盖写碰撞旧版本）；遇 `504`、超时或断连等未知写回执时，调用 `_verify_object_digest()` 流式 `GET` 并逐字节核验**长度与 SHA-256**（避免同长度旧对象误判），未匹配才进行指数退避重试。`broker_publish_reliable()` 使用确定性幂等键 `dlq:{job_id}:{dlq_id}` 并对 `429`/`503`/超时做退避重试。
- **缓存版本化防旧值回填与快速降级自愈**：`jobs.rev` 随每次状态/计数变更单调递增，缓存键使用 `sf:job:{tenant_id}:{job_id}:v{rev}` 与 `sf:summary:{tenant_id}:{job_id}:v{rev}`（值内亦带 `_rev`），使在途旧版本异步写入不可能覆盖新版本条目，且仅在确实写过缓存时异步尽力删除旧键。Cache 客户端使用 `0.35s` 短超时与 `0.5s` 半开单飞熔断器，故障时快速回源 SQLite 返回 `200` 并标记 `degraded_cache: true`，恢复后在 `/health` 探测或半开探测成功时自动闭合熔断并恢复 `degraded_cache: false`。

## 4. 五条可核验核心工程声明（C1–C5，评委将逐条对照源码核实）

- **C1（流式协议解析与边界防御）**：`streamforge/parser.py` 中的 `iter_binary_frames()` / `_iter_binary_frames_cursor()` 与 `iter_text_records()` / `_iter_text_records_cursor()` 实现 `SFB1`/`SFB2` 混合流式拆帧与 `UTF-8 -> GB18030 -> replace` 逐行解码；通过 `_find_next_magic()`、`_has_trailing_magic_prefix()`、`pos + 4` 重同步与 `_decompress_gzip_limited()`（硬上限 `2_097_152` 字节）防御坏版本、坏 `tenant_len`/非法租户字符集、超长负载、CRC32 失败、解压炸弹、流尾截断半帧与短魔数前缀（`S`/`SF`/`SFB`），解析缓冲消费后即时裁剪。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：`streamforge/storage.py` 中 `HubStorage` 使用 SQLite WAL（`synchronous=FULL`、`cache_size=-8192`、`mmap_size=0`）与 `WITHOUT ROWID` 的 `seen_events` 表实现高基数有界内存去重；`commit_source_batch()` 在单一 `BEGIN IMMEDIATE` 事务中原子写入检查点偏移、`next_part_seq` 分片号、`clean_parts`、`pending_blobs`、聚合与未发布死信；`streamforge/server.py` 启动时调用 `get_jobs_needing_recovery()` 自动续跑与补刷；`idempotency_keys` 持久化 `(tenant_id, idempotency_key)` 并在 `create_job_atomic()` 原子建单；`handle_replay_dlq()` 结合 `_get_replay_lock()` 与 `replay_dlq_atomic()` 防护并发重放竞态并按 `summary_dirty` 兜底刷盘汇总。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：`streamforge/server.py` 与 `streamforge/pipeline.py` 将文件解析放入 `parse_pool`、SQLite 提交放入单线程 `db_pool` 保持事件循环非阻塞；`handle_submit_job()` 先做幂等预检再通过 `_reserved_slots` 与 `broker_publish_once_for_submit()` 传导本地队列及 Broker `429`/`503` 背压（附带正整数 `Retry-After`）；`streamforge/clients.py` 的 `objectstore_put_bytes()` 使用含 SHA-256 的 `Idempotency-Key` 并在 `504`/超时/断连时通过 `_verify_object_digest()` 逐字节核验长度与 SHA-256；`cache_get()`/`cache_put()` 采用 `0.35s` 短超时与 `0.5s` 半开单飞熔断降级自愈，配合 `:v{rev}` 版本化键防止旧值回填。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：`streamforge/server.py` 通过 `_resolve_request_tenant()` 校验 `X-Tenant-ID` 与请求体 `tenant_id` 一致性及字符集，`_authorize_job()` 在接触缓存前校验作业归属（跨租户返回 `403`），缓存键与 `idempotency_keys` 均纳入 `tenant_id`；`StreamForgeHub._heap` 按 `(PRIORITY_ORDER[priority], seq)` 实现 `high > normal > low`（同级 FIFO）调度，并在 `pipeline.py` 按 `SFB2` 帧头优先原则为洁净记录写入 `tenant_id`；`HubStorage._apply_v2_migration()` 在不删历史表的前提下原地补齐 `jobs.tenant_id`（老作业默认归属 `default`）、`dlq_entries.frame_tenant_id` 并无损升级 `idempotency_keys` 主键，在途 Stage 1 作业重启自动接管完成。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：`cli/sfctl.ts` 使用可擦除 TypeScript 语法直跑于 Node 24，通过 `streamObjectLines()` 以 Web ReadableStream + `TextDecoder` 逐行流式读取对象存储分片；`cmdVerify()` 实现默认全扫描、`--sample N` 累计达到上限立即取消流式扫描以及 `--full` 重算 `(device_id, metric)` 聚合（容差 `1e-3`），同时兼容无 `tenant_id` 的 Stage 1 记录与有 `tenant_id` 的 Stage 2 记录；`cmdDiagnose()` 流式分页拉取 DLQ 并以 `drain` 背压写出 `header`/`device_summary`/`dlq_record`/`anomaly`/`footer` NDJSON；`parseTenant()` 与 `tenantHeaders()` 透传 `--tenant`（`X-Tenant-ID`），统一映射 `0/2/3/4/5` 退出码。

## 5. 已知权衡与局限性

- **CLI 去重核验内存**：`cli/sfctl.ts` 的 `cmdVerify()`（非抽样与 `--full` 模式）和 `cmdDiagnose()` 在内存 `Set<string>` 中保存已扫描 `event_id` 以检测落盘重复；对于千万级唯一记录的超大规模单作业，CLI 内存将随记录数线性增长。
- **提交时 Broker 探针与可用性权衡**：`handle_submit_job()` 在接收新作业时向 `jobs:submit` 发布一条轻量事件并在出队时通过 `broker_drain_submit_topic()` 消费确认，以主动感知下游 `429` 拥塞背压；代价是当 Broker 在提交瞬间完全不可用时，新作业提交会返回 `503` + `Retry-After: 1`（已存在作业的幂等重试不受影响，直接返回 `200`）。
- **单机 SQLite 写序列化**：`HubStorage` 通过单连接 `RLock` 与单线程 `db_pool` 串行提交事务，换取了零 `SQLITE_BUSY` 锁争用、严密强杀一致性与严格有界内存，但不适合多 Hub 进程共享同一 `state_dir` 横向扩展。
- **流尾短魔数前缀启发式**：`_has_trailing_magic_prefix()` 会把文件末尾任意以 `S`、`SF` 或 `SFB` 结尾的残尾计为 1 个损坏帧，从而准确捕获在魔数内部截断的半帧；但若流末尾恰好存在以字母 `S` 结尾的无意义纯噪声字节，也会产生 1 次额外损坏帧计数。
- **非抢占式优先级执行**：优先级队列（`high > normal > low`）在工作槽位饱和且存在排队时决定出队顺序，不会强行中断已在执行中的低优先级作业批处理。
