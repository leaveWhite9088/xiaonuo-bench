# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

本系统采用分层异步架构，由 Python 3.12 异步服务端（`streamforge/`）与 Node 24 原生 TypeScript 运维工具（`cli/sfctl.ts`）组成：
- **协议解析层（`streamforge/parser.py`）**：提供纯流式生成器 `iter_binary_frames`、`iter_text_records` 与 `iter_source_records`，支持 `.sfb` 二进制帧与混合编码文本日志的按需流式读取。
- **状态存储层（`streamforge/storage.py`）**：基于 SQLite WAL 模式（`StateStore`）持久化作业元数据、文件断点检查点、高基数有界去重集合、增量聚合统计、死信记录与待上传分片。
- **异步流水线与下游客户端（`streamforge/pipeline.py`, `streamforge/clients.py`）**：通过 `asyncio.to_thread` 与有界 `asyncio.Queue` 解耦文件解析、清洗去重和并发落盘，并封装官方只读 Broker / Cache / ObjectStore 的容错客户端。
- **HTTP 服务层（`streamforge/server.py`）**：基于 `aiohttp.web` 提供作业提交、查询、汇总、死信重放、恢复与指标接口。
- **两阶段演进**：Stage 1 奠定了 `SFB1` 解析、SQLite WAL 状态持久化与四阶段流水线基础；Stage 2 在不删库的前提下，通过 `PRAGMA table_info` 检查实现原地无损迁移（为 `jobs` 补齐 `tenant_id` 并重塑 `idempotency_keys` 复合主键 `(tenant_id, idem_key)`），同时扩展 `SFB2` 混合帧解析、租户隔离、优先级抢占调度与 CLI `--tenant` 支持。

## 2. 流式摄取、内存控制与异步并发设计

- **混合二进制帧解析与损坏重同步**：`iter_binary_frames` 使用定长 `bytearray` 缓冲区配合偏移指针 `pos` 定期压缩前缀，同时扫描 `b"SFB1"` 与 `b"SFB2"` 魔数。遇到非法版本号、非法 `msg_type`、越界 `tenant_len` 或 `payload_len`、非法 `tenant_id` 字符集、CRC32 校验失败或尾帧截断时，计入 `corrupt_frames` 并将 `pos += 1` 向后重同步至下一处合法帧起点。可选 gzip 负载通过 `zlib.decompressobj` 配合 `MAX_DECOMPRESSED_LEN = 2_097_152` 上限受控解压，防止压缩炸弹 OOM。
- **混合编码逐行兜底**：`iter_text_records` 逐行流式读取字节流，按 `utf-8` 严格解码 → `gb18030` 严格解码 → `utf-8 (errors="replace")` 顺序兜底并统计 `encoding_fallbacks`。
- **高基数有界内存**：去重集合 `seen_events(job_id, event_id)` 与聚合表 `job_aggregates` 均以 `WITHOUT ROWID` 落盘于 SQLite WAL，并设置 `PRAGMA cache_size=-16384`（约 16MB 页缓存上限）与 500 条分批提交，内存占用不随事件基数线性膨胀。
- **非阻塞与背压**：文件解析和 SQLite 事务均在 `asyncio.to_thread` 中执行，避免阻塞事件循环；`JobExecutor.run_job` 使用有界 `sink_queue` 实现阶段间流量控制；`HubService.handle_create_job` 在本地排队达到 `queue_capacity` 或下游 `BrokerClient.backpressure_remaining_sec() > 0` 时返回 `429` 与 `Retry-After` 响应头。

## 3. 故障恢复、并发一致与多组件容错降级

- **强杀零丢失零重复增量续跑**：`StateStore.commit_batch` 在单个 SQLite `BEGIN IMMEDIATE` 事务内原子完成去重插入、`pending_parts` 待传分片写入、`dlq_records` 写入、`job_aggregates` 增量更新与 `file_checkpoints` 偏移推进。事务提交后由 Sink 协程上传 ObjectStore 并发布 Broker 死信，完成后清理 `pending_parts` 与标记 `published = 1`。服务重启后自动扫描未完成作业，先补传 `pending_parts` 与未发布死信，再从二进制精确字节偏移（`seek`）或文本行号继续增量解析。
- **并发死信重放保护**：`handle_dlq_replay` 按 `job_id` 持有 `asyncio.Lock`，并在 `StateStore.apply_dlq_replay_results` 事务内二次校验 `replayed == 0` 后更新状态与计数，防止并发重放导致重复落盘。
- **下游容错与缓存降级自愈**：`ObjectStoreClient.put_object` 与 `BrokerClient.publish` 在遇到 `429`/`5xx`/网络超时时携带确定性 `Idempotency-Key` 进行指数退避重试，避免写超时未知回执引发丢单或重复写；`CacheClient` 采用 `0.35s` 短超时与 `0.8s` 失败冷却期快速回源，返回 `degraded_cache: true`，待 `/health` 或冷却期后探测成功即自动恢复 `degraded_cache: false`。

## 4. 五条可核验核心工程声明（C1–C5）

- **C1（流式协议解析与边界防御）**：在 [streamforge/parser.py](streamforge/parser.py) 的 `iter_binary_frames`、`iter_text_records`、`iter_source_records` 与 `_decompress_gzip_bounded` 中实现；同时支持 `SFB1`/`SFB2` 混合帧流式拆帧、损坏帧 `pos += 1` 重同步、2 MiB 解压上限防御及 UTF-8/GB18030/replace 逐行兜底。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：在 [streamforge/storage.py](streamforge/storage.py) 的 `StateStore.commit_batch`、`seen_events`、`file_checkpoints`、`pending_parts` 与 `apply_dlq_replay_results`，以及 [streamforge/pipeline.py](streamforge/pipeline.py) 的 `JobExecutor._recover_pending_outputs` 和 [streamforge/server.py](streamforge/server.py) 的 `HubService.startup`、`handle_dlq_replay`（每作业 `asyncio.Lock` + 事务内 `replayed == 0` 校验）中实现。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：在 [streamforge/pipeline.py](streamforge/pipeline.py) 中通过 `asyncio.to_thread` 与有界 `sink_queue` 实现非阻塞流式处理；在 [streamforge/clients.py](streamforge/clients.py) 的 `ObjectStoreClient.put_object`、`BrokerClient.publish`（携带 `Idempotency-Key` 指数退避重试并记录 `429` 限流窗口）与 `CacheClient`（`0.35s` 短超时快速降级与自动自愈）以及 [streamforge/server.py](streamforge/server.py) 的 `handle_create_job`（队列/下游背压返回 `429` + `Retry-After`）中实现。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：在 [streamforge/storage.py](streamforge/storage.py) 的 `StateStore._init_schema` 中原地检查 `PRAGMA table_info` 并无损补齐 `jobs.tenant_id` 与迁移 `idempotency_keys` 至 `(tenant_id, idem_key)` 复合主键；在 [streamforge/server.py](streamforge/server.py) 中通过 `_extract_tenant_from_header`、跨租户 `403` 拦截、`t:{tenant_id}:job:{job_id}:*` 租户隔离缓存键与 `asyncio.PriorityQueue`（`high=0, normal=1, low=2`）实现多租户隔离与优先级抢占调度。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：在 [cli/sfctl.ts](cli/sfctl.ts) 中基于 Node 24 原生 TypeScript 实现 `cmdStatus`、`cmdDlqReplay`、`cmdVerify`（`streamNdjsonLines` 逐行流式读取、支持 `--sample` 提前取消流及 `--full` 聚合核验）与 `cmdDiagnose`（流式输出 NDJSON），支持 `--tenant` 请求头透传与 `0/2/3/4/5` 退出码映射。

## 5. 已知权衡与局限性

- `StateStore` 使用单 SQLite 连接配合 `threading.Lock` 在工作线程串行化事务写入，在极高并发多作业同时写入场景下存在单库锁竞争，但通过 500 条批量提交显著降低了事务频率。
- `CacheClient` 处于降级冷却期（`0.8s`）内会直接回源，这意味着在 Cache 恢复后的最多 `0.8s` 窗口内仍可能短暂走回源路径，冷却期结束后下一次请求即刻自愈。
