# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

系统划分为 Python 异步核心服务（`streamforge/` 五个正交模块）与 Node 24 原生 TypeScript 运维诊断 CLI（`cli/sfctl.ts`）：

- **解析层（`streamforge/parser.py`）**：提供无状态流式解析器 `iter_binary_frames`、`iter_text_records`、`iter_source_records` 以及带精确字节/行号断点进度增量的 `iter_binary_stream_events` 与 `iter_text_stream_events`。Stage 2 在共享核心 `_iter_binary_core` 中无缝合入 `SFB2`（魔数 `b"SFB2"`、`version=2`、变长 `tenant_bytes` 与高优先级标志位 `0x0002`），与 `SFB1` 共享统一的拆帧与重同步循环。
- **持久化状态与事务发件箱层（`streamforge/storage.py`）**：基于本地 SQLite WAL（`hub_state.db`）构建 `StateStore`，承载作业元数据（`jobs`）、租户级幂等键（`idempotency_keys_v2`）、分片断点（`file_checkpoints`）、无 `ROWID` 紧凑去重索引（`seen_events`）、增量聚合表（`job_aggregates`）、死信表（`dlq_records`）以及洁净分片预写发件箱（`pending_uploads`）。Stage 2 启动时通过 `_init_and_migrate_db` 执行非破坏式原地迁移，不删除任何 Stage 1 历史表或记录。
- **下游组件通信层（`streamforge/clients.py`）**：`DownstreamClients` 统一管理 `aiohttp.ClientSession` 连接池，实现 ObjectStore 内容哈希校验落盘、Broker 幂等死信发布与 `429` 拥塞探测排空，以及带 `(tenant_id, state_version)` 双维键隔离的 Cache 短超时读穿降级。
- **异步清洗与调度流水线（`streamforge/pipeline.py`）**：提供纯函数 `clean_record` 与多阶段异步引擎 `PipelineEngine`。Stage 1 使用有界队列调度，Stage 2 平滑升级为 `asyncio.PriorityQueue`（`PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}` 配合严格单调递增 `_fifo_counter`），实现同优先级先来先服务、高优先级抢占出队。
- **HTTP 接入层（`streamforge/server.py`）**：`HubApplication` 基于 `aiohttp.web` 暴露全部规范接口，通过 `_extract_header_tenant` 与 `_authorize_job_access` 统一拦截非法租户与跨租户越权请求。
- **运维诊断 CLI（`cli/sfctl.ts`）**：纯标准库（`node:fs`、`node:readline`、`node:stream`、全局 `fetch`）实现 `status`、`dlq replay`、`verify` 与 `diagnose` 四大子命令，在 Stage 2 中扩展 `--tenant` 与 `X-Tenant-ID` 透传，兼容校验 Stage 1 无 `tenant_id` 与 Stage 2 含 `tenant_id` 的洁净分片记录。

## 2. 流式摄取、内存控制与异步并发设计

1. **`SFB1` / `SFB2` 混合流式拆帧与精确重同步**：
   - `_iter_binary_core` 采用可原地紧缩的 `bytearray` 滑动缓冲区（当已消费游标 `pos >= 65536` 且超过半数缓冲时原地 `del buf[:pos]`），在任意 `chunk_size`（含极端 `chunk_size=1`）下均保持百 KB 级常量缓冲开销。
   - `_find_next_frame_magic` 同时检索最早出现的 `b"SFB1"` 或 `b"SFB2"`。遇到非法版本、非法 `msg_type`、`tenant_len` 越界（非 `1..64`）、非法租户字符集、`payload_len > 65536` 或 `zlib.crc32(memoryview(buf)[...])` 失败时，精确计入 `corrupt_frames += 1`，并将游标推进 `pos += 4` 越过当前魔数继续搜索后续合法帧，绝不丢失紧随其后的正常帧。
   - 针对跨分块边界保留末尾最多 3 字节防止魔数被切断；到达流尾（EOF）时精准识别截断帧头、截断负载以及紧接合法帧尾或流末的短魔数前缀（`b"S"` / `b"SF"` / `b"SFB"`），同时排除普通非魔数尾部噪声（如以 `'S'` 结尾的普通文本噪声），避免漏计或重计损坏帧。
   - 对置位 `0x0001` 的 gzip 负载，通过 `_decompress_gzip_bounded` 按 `64KB` 分块流式解压并强制拦截超过 `2,097,152` 字节的压缩炸弹（计入 `corrupt_frames`）；若外层 CRC32 合法但内部 gzip/UTF-8/JSON/KV 损坏，则计入 `data_frames` 并产出 `parse_error` 交由下游隔离至 DLQ。
2. **混合编码逐行兜底**：
   - `_decode_text_line` 对原始二进制行严格按 `utf-8` → `gb18030` → `utf-8(errors="replace")` 顺序解码，后两步触发时累加 `encoding_fallbacks`；二进制文件流读取使用 `BufferedReader.readline()` 配合 `fh.tell()`，实现字节级可定位续读。
3. **高基数有界内存与非阻塞事件循环**：
   - 去重键持久化于 SQLite `seen_events(job_id, event_id) WITHOUT ROWID` B-Tree 表，并通过 `PRAGMA cache_size=-8192` 将页缓存严格限制在约 `8MB`，彻底消除百万级高基数 `event_id` 在 Python 堆中维护 `set` 导致的内存膨胀。
   - 磁盘分批解析（`_read_next_parsed_batch`，每批最多 `1000` 条）、清洗（`_clean_batch_sync`）与 SQLite 事务提交全部通过 `ThreadPoolExecutor` 卸载至工作线程执行；单文件内部通过有界 `batch_queue(maxsize=3)` 与 `sink_queue(maxsize=4)` 串联 `ingest`、`parse`、`clean_dedup`、`aggregate_sink` 四阶段，确保高负载期间 `aiohttp` 事件循环保持毫秒级响应。

## 3. 故障恢复、并发一致与多组件容错降级

1. **预写发件箱（Transactional Outbox）与零孤儿强杀恢复**：
   - 在 `StateStore.commit_pipeline_batch` 的单个 `BEGIN IMMEDIATE` 事务内，原子完成：`seen_events` 去重、`job_aggregates` 增量更新、`dlq_records` 入库（确定性主键 `make_dlq_id` 防重）、从持久化 `jobs.next_part_seq` 分配全局唯一单调分片号并将序列化后的 NDJSON 分片字节与 `sha256_hex` 写入 `pending_uploads` 表，同时推进 `file_checkpoints(byte_offset, line_no, completed)` 与递增 `state_version`。
   - 任何时刻遭遇进程强杀（`SIGKILL` / `TerminateProcess`）：未提交批次从未触碰外部 ObjectStore 或 Broker，绝不产生孤儿分片或分片序号竞态；已提交但尚未完成网络上传的批次保存在 `pending_uploads`（`uploaded=0`）与 `dlq_records`（`published=0`）中。重启后 `PipelineEngine.start` 自动扫描未完成作业，先调用 `_flush_outbox` 幂等补齐未确认上传（上传确认后置 `body_bytes = NULL` 释放磁盘），再对各未完成文件直接 `fh.seek(byte_offset)` 从精确断点续跑，保证零丢失、零重复与统计守恒。
2. **并发提交与并发死信重放互斥保护**：
   - `HubApplication.handle_submit_job` 通过 `self._submit_lock` 配合 `StateStore.create_job_atomic`（`BEGIN IMMEDIATE` 事务）彻底消除并发无 `job_id`、相同 `Idempotency-Key` 提交时的竞态窗口。
   - `PipelineEngine.replay_dlq` 获取作业级互斥锁 `self.get_job_lock(job_id)`，并在 `StateStore.apply_dlq_replay_atomic` 事务内二次核验 `replayed == 0` 状态、`seen_events` 去重与 `valid_records / duplicate_records / dlq_records` 守恒迁移，确保并发重放请求绝不重复落盘或破坏账目守恒。
3. **下游写超时未知回执内容哈希核验与缓存版本化防旧值回填**：
   - `DownstreamClients.put_object` 发送携带内容摘要的 `Idempotency-Key: put:{bucket}:{key}:{expected_sha256}`；当遭遇 `504` 或 `asyncio.TimeoutError` 等未知回执时，调用 `_verify_remote_object_content` 流式拉取远端对象核验字节长度与完整 `SHA-256`（及 32/64 位十六进制 `ETag`），杜绝像 `summary.json` 覆盖写时“字节长度恰巧相同但内容仍为旧版本”导致的漏写误判。
   - 缓存键采用 `sf:v2:{tenant_id}:{namespace}:{job_id}:ver:{state_version}`。每次作业进度提交、状态流转或死信重放均在 SQLite 事务内原子递增 `state_version`，从根源上杜绝慢速读请求并发回填旧快照，以及 Cache 宕机期间漏删失效键在恢复后命中陈旧数据的问题。Cache 请求设置 `0.25s` 短超时，故障时毫秒级回源 SQLite 并标记 `degraded_cache: true`，恢复后自动归零。

## 4. 五条可核验核心工程声明（C1–C5，评委将逐条对照源码核实）

- **C1（流式协议解析与边界防御）**：在 `streamforge/parser.py` 的 `_iter_binary_core`、`iter_binary_frames`、`_decompress_gzip_bounded`、`parse_kv_line` 与 `iter_text_records` 中实现。使用可紧缩 `bytearray` 滑动缓冲与 `_find_next_frame_magic` 支持任意 `chunk_size` 下的 `SFB1`/`SFB2` 混合流式拆帧、损坏帧 `pos += 4` 重同步、流尾短魔数前缀（`b"S"`/`b"SF"`/`b"SFB"`）截断识别、单帧解压 `2,097,152` 字节上限流式拦截，以及 `UTF-8 → GB18030 → UTF-8(replace)` 逐行解码回退统计。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：在 `streamforge/storage.py`（`StateStore.commit_pipeline_batch`、`apply_dlq_replay_atomic`、`seen_events WITHOUT ROWID`、`file_checkpoints`、`pending_uploads`、`idempotency_keys_v2`）与 `streamforge/pipeline.py`（`PipelineEngine.start`、`_flush_outbox`、`replay_dlq`）中实现。通过持久化单调 `next_part_seq` 与事务发件箱杜绝多文件并发强杀时的分片序号竞态与孤儿分片；通过 `HubApplication._submit_lock` 与 `PipelineEngine.get_job_lock` 分别消除并发无 `job_id` 同幂等键提交竞态与并发死信重放竞态。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：在 `streamforge/pipeline.py`（`ThreadPoolExecutor` 卸载解析/清洗/SQLite I/O，有界队列 `batch_queue`/`sink_queue`）、`streamforge/server.py`（`handle_submit_job` 检查 `is_queue_full()` 与 `probe_broker_admission` 返回 `429` + 正整数 `Retry-After`）及 `streamforge/clients.py`（`put_object` 配合 `_verify_remote_object_content` 在 `504`/写超时下校验完整 `SHA-256` 内容哈希，`cache_get_versioned`/`cache_put_versioned` 基于 `(tenant_id, state_version)` 版本化键实现 `0.25s` 短超时降级自愈且防旧值回填）中实现。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：在 `streamforge/server.py`（`_extract_header_tenant`、`_authorize_job_access` 校验 `X-Tenant-ID` 与请求体 `tenant_id`，跨租户访问统一返回 `403`）、`streamforge/clients.py`（缓存键隔离 `sf:v2:{tenant_id}:...`）、`streamforge/pipeline.py`（`asyncio.PriorityQueue` 按 `PRIORITY_RANK` 实现 `high > normal > low` 抢占及同优先级 FIFO）与 `streamforge/storage.py`（`_init_and_migrate_db` 通过 `PRAGMA table_info` 原地 `ALTER TABLE` 补齐 `jobs.tenant_id`、`dlq_records.frame_tenant_id`/`protocol_version`，并将老表 `idempotency_keys` 无损同步至 `idempotency_keys_v2`，全程零 `DROP TABLE` 并自动接管 Stage 1 在途未完成作业）中实现。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：在 `cli/sfctl.ts` 的 `cmdStatus`、`cmdDlqReplay`、`cmdVerify` 与 `cmdDiagnose` 中实现。基于 `Readable.fromWeb` + `readline.createInterface` 逐行流式扫描 ObjectStore 分片（`--sample N` 达标即刻中断流拉取，`--full` 流式重算 `(device_id, metric)` 的 `count`/`sum` 比对 `1e-3` 容差），`diagnose` 基于 `fs.createWriteStream` 与 `drain` 背压流式写出有序 NDJSON，支持 `--tenant` 注入 `X-Tenant-ID` 并严格映射退出码 `0/2/3/4/5`。

## 5. 已知权衡与局限性

- **作业级优先级抢占粒度**：当前 `asyncio.PriorityQueue` 在作业调度层对排队中的待执行作业实施严格 `high > normal > low` 抢占；已在运行中的低优先级作业会按批次快速释放线程执行器时间片，但不会在单文件半途主动挂起让出活跃作业槽位，以避免频繁挂起引发额外的断点切换开销。
- **本地单节点状态存储**：`StateStore` 基于单机 SQLite WAL 模式构建，针对基准设定的单 Hub 实例多并发场景可提供极高吞吐与强事务一致性，但若需水平扩展为多实例无共享 Hub 集群，则需将状态协调层替换为外部事务数据库。
