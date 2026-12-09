# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

系统由 Python 3.12 异步处理中枢（`streamforge/`）与 Node 24 原生 TypeScript 运维工具（`cli/sfctl.ts`）构成：

- **`streamforge/parser.py`（协议摄取层）**：负责 `SFB1` / `SFB2` 二进制帧与混合编码文本日志（`.log` / `.txt` / `.ndjson`）的流式拆帧、异常重同步与游标追踪。
- **`streamforge/pipeline.py`（清洗与流水线生产层）**：负责字段别名映射、UTC 时间标准化、单位换算、死信记录构建（确定性 `dlq_id`）及分批产出（`iter_file_batches`）。
- **`streamforge/storage.py`（双层持久化存储层）**：由全局注册库 `hub.db`（`HubStorage`）与单作业独立事务库 `jobs/{job_id}/job.db`（`JobStore`）组成，隔离作业间写锁并保证单作业每批次去重、检查点、聚合与死信的单事务原子性。
- **`streamforge/clients.py`（多组件容错协同层）**：封装 `BrokerClient`、`ObjectStoreClient` 与 `CacheClient`，落实幂等键投递、504/超时内容哈希核验、429 背压传导与缓存熔断自愈。
- **`streamforge/server.py`（`aiohttp` 调度与服务层）**：`StreamForgeHub` 通过优先级堆调度器、`ThreadPoolExecutor` 与有界 `asyncio.Queue` 衔接各阶段，提供完整 REST API 与重启自动接管。
- **`cli/sfctl.ts`（运维诊断 CLI）**：基于 Node 24 原生 TypeScript 与 Web `ReadableStream` 实现 `status`、`dlq replay`、`verify` 与 `diagnose`。

**Stage 1 → Stage 2 平滑演进**：在保留 Stage 1 全部接口与语义的前提下，Stage 2 增量扩展了 `SFB2` 帧头租户解析、HTTP/CLI 全链路多租户隔离与越权拒绝（`403`）、`hub.db` 原地无损迁表（`schema_version` `1 → 2`）以及基于优先级队列的跨租户隔离调度。

## 2. 流式摄取、内存控制与异步并发设计

1. **跨版本二进制拆帧与损坏重同步**：`iter_binary_frames_with_cursor` 在同一流中同时检索 `b"SFB1"` 与 `b"SFB2"` 魔数，流缓冲末尾保留最多 3 字节以防魔数跨 `chunk_size` 边界被截断；对非法版本、`msg_type`、`tenant_len`（`SFB2` 须在 `[1, 64]` 且满足 `^[A-Za-z0-9._-]{1,64}$`）、`payload_len > 65536`、CRC32 校验失败及尾帧截断，计入 `corrupt_frames += 1` 后按 `pos += 4` 向后重同步，避免跳过嵌入损坏区内部的合法帧起点；gzip 解压使用 `gzip.GzipFile.read(2_097_152 + 1)` 上限读取，解压超限判为损坏帧（`corrupt_frames += 1`）防止内存放大，格式损坏或非法 UTF-8 则计入 `data_frames += 1` 并产出 `ERR_BAD_PAYLOAD` 交由死信通道。
2. **混合编码逐行兜底**：`iter_text_records_with_cursor` 逐行读取字节流，按 `utf-8` 严格 → `gb18030` 严格 → `utf-8(errors="replace")` 顺序解码并统计 `encoding_fallbacks`。
3. **高基数有界内存与非阻塞背压**：解析缓冲按 `compact_threshold` 及时前移清理；去重由 16,384 容量 `OrderedDict` 热缓存配合 SQLite `seen_events` 表（`PRAGMA cache_size=-4096` 限制页缓存约 4MB）完成。文件解析与清洗在 `ThreadPoolExecutor` 中按 `batch_size=1000` 产出，通过 `asyncio.run_coroutine_threadsafe(batch_queue.put(batch), loop).result()` 写入容量为 `file_conc * 2` 的 `asyncio.Queue`，实现从下游落盘到磁盘读取的自然背压且全程不阻塞 `asyncio` 事件循环。

## 3. 故障恢复、并发一致与多组件容错降级

1. **原子检查点与断点续传**：`JobStore` 将 `seen_events`、`file_checkpoints`（字节偏移 `committed_byte_offset` 与行号 `committed_line_no`）、`job_aggregates`、`dlq_items` 与 `job_progress` 纳入单库单事务 `commit_batch`。每批先幂等上传 `jobs/{job_id}/clean/part-{part_seq:05d}.ndjson` 与发布 `dlq:{job_id}`，再原子提交 SQLite 事务。Hub 重启后 `start()` 扫描 `hub.db` 未完成作业，按 `committed_byte_offset` `seek` 续跑，确保零丢失、零重复与账目守恒。
2. **并发提交与重放防竞态**：`POST /api/v1/jobs` 由 `_submit_lock` 串行化幂等与冲突判定；`POST /api/v1/jobs/{job_id}/dlq/replay` 由按 `job_id` 分配的 `_job_locks` 串行化，并与批次落盘共用同一作业锁，配合 `dlq_items.replayed` 标志与 `commit_replay` 事务杜绝重复写入。
3. **下游容错与缓存降级自愈**：`ObjectStoreClient.put_object` 携带 `Idempotency-Key`，遇 `504` 或超时先通过 `_verify_written_object` 拉取对象比对字节长度与完整 SHA-256 哈希后再决定跳过或退避重试；`BrokerClient.publish` 遇 `429` 记录 `congested_until` 并向 `POST /api/v1/jobs` 传导 `429 + Retry-After`；`CacheClient` 采用 `0.35s` 短超时与 `1.0s` 熔断冷却，故障时快速回源 SQLite 返回 `degraded_cache: true`，并由 `/health` 实时探测与 `_cache_heal_loop` 自动自愈，同时缓存值附带 `_epoch`、`_tenant` 与 `_seq` 校验防止并发旧值回填。

## 4. 五条可核验核心工程声明（C1–C5，评委将逐条对照源码核实）

- **C1（流式协议解析与边界防御）**：实现于 `streamforge/parser.py` 中的 `iter_binary_frames_with_cursor`、`iter_binary_frames`、`_decompress_gzip_bounded`、`iter_text_records_with_cursor`、`parse_kv_line` 与 `iter_source_records`；同一二进制流中通过 `_find_next_magic` 同时解析 `SFB1`（`version=1`）与 `SFB2`（`version=2`、`tenant_len` `[1, 64]` 与 `TENANT_ID_RE` 校验），跨 chunk 保留末尾最多 3 字节防止魔数截断，损坏头/CRC/超限解压按规则计入 `corrupt_frames` 并以 `pos += 4` 重同步，单帧解压上限通过 `gzip.GzipFile.read(2_097_152 + 1)` 强制封顶。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：实现于 `streamforge/storage.py`（`JobStore`、`HubStorage`）与 `streamforge/server.py`；每作业独立 `state_dir/jobs/{job_id}/job.db` 以 `PRAGMA cache_size=-4096` 与 16,384 上限 `OrderedDict` 约束内存，在 `commit_batch` 单事务内原子提交 `seen_events`、`file_checkpoints`（`committed_byte_offset`/`committed_line_no`）、`job_aggregates`、`dlq_items` 与 `job_progress`；服务启动 `StreamForgeHub.start` 扫描未完成作业自动 `seek` 续传；`handle_create_job`（`_submit_lock` + `idempotency_keys`）与 `handle_dlq_replay`（`_job_locks` + `commit_replay`）消除并发提交与并发死信重放竞态。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：实现于 `streamforge/server.py` 与 `streamforge/clients.py`；同步文件解析、清洗与 SQLite 读写全部经 `ThreadPoolExecutor` 异步调度，通过有界 `batch_queue` 传导背压；`POST /api/v1/jobs` 对本地队列满（`_queued_jobs >= queue_capacity`）与 `BrokerClient.is_congested()` 返回 `429` 及正整数 `Retry-After`；`ObjectStoreClient.put_object` 携带 `Idempotency-Key` 并在 `504`/超时后调用 `_verify_written_object` 校验完整 SHA-256；`CacheClient` 采用 `0.35s` 短超时与 `1.0s` 冷却熔断，结合 `/health` 探测与 `_cache_heal_loop` 自愈，且 `_serve_cached_job_view` 通过 `_epoch`/`_tenant`/`_seq` 与 `_invalidate_cache` 防止脏读回填。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：实现于 `streamforge/storage.py`（`_migrate_stage1_to_stage2_locked`）、`streamforge/server.py`（`_resolve_header_tenant`、`_authorize_job`、`_scheduler_loop`）与 `streamforge/pipeline.py`（`resolve_record_tenant`）；`hub.db` 启动时原地检测并 `ALTER TABLE jobs ADD COLUMN tenant_id DEFAULT 'default'`、无损迁入 `(tenant_id, idem_key)` 主键表（`schema_version` 升至 `'2'`），完整保留 Stage 1 历史已完成/在途作业及死信；所有查询/重放/恢复接口通过 `_authorize_job` 拦截跨租户请求返回 `403` 且缓存键按 `{tenant_id}:{job_id}` 隔离；调度器按 `heapq` `(priority_rank, queue_seq, job_id)` 执行 `high > normal > low` 抢占调度，各作业独立 `job.db` 隔离单租户异常负载。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：实现于 `cli/sfctl.ts`（`cmdStatus`、`cmdDlqReplay`、`cmdVerify`、`cmdDiagnose`、`streamObjectLines`、`writeNdjsonLine`、`getTenantFlag`）；通过 `resp.body.getReader()` 流式逐行解析对象存储洁净分片，支持默认全量唯一数核验、`--sample N` 达标即 `reader.cancel()` 提前终止与 `--full` 流式重算聚合（`1e-3` 容差），`diagnose` 分页流式消费 DLQ 并逐行写出带背压处理的 NDJSON（`header` / `device_summary` / `dlq_record` / `anomaly` / `footer`），全子命令支持 `--tenant` 透传 `X-Tenant-ID`、兼容含与不含 `tenant_id` 的洁净记录，并严格映射 `0/2/3/4/5` 退出码。

## 5. 已知权衡与局限性

1. **单作业内写入顺序串行化**：为保证每批次去重、`part-{seq}.ndjson` 命名与 SQLite 检查点严格无竞态且无孤儿分片，单作业的去重落盘阶段采用按批次串行提交（前端多文件解析与清洗仍并行）；在极大单作业、极高对象存储网络延迟下吞吐受限于批大小（1,000 条/批）与单提交链路延迟。
2. **高基数去重磁盘索引开销**：使用每作业独立 SQLite B-Tree（`seen_events`）将内存占用封顶在数 MB 内，但在千万级以上极高基数随机 `event_id` 场景下，随机主键插入会导致 SQLite 索引写入放大，吞吐低于布隆过滤器 + LSM 分层存储方案。
3. **跨租户同优先级公平性**：调度器遵循契约在同优先级内严格先来先服务（FIFO），因此同一优先级下先提交大量大作业的租户仍会排队占用同优先级后序租户的槽位，需依赖 `high` 优先级抢占区分保障关键业务。
