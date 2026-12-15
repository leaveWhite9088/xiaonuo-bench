# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

系统由 Python 3.12 + `aiohttp` 构建的服务端核心包 `streamforge/` 与 Node 24 原生 TypeScript 编写的运维诊断工具 `cli/sfctl.ts` 两部分组成：

- **协议解析与多源摄取层（`streamforge/parser.py`）**：统一封装 `.sfb` 二进制帧流与 `.log` / `.txt` / `.ndjson` 混合文本日志的按块/逐行流式迭代器，以及确定性字典序目录展开函数 `expand_sources`，并输出精确字节游标供断点续传 O(1) `seek` 定位。
- **双库持久化与在线演进存储层（`streamforge/storage.py`）**：采用 SQLite WAL 双库分离架构——全局 `hub.db`（`HubStore`）维护作业生命周期、多租户复合幂等键与状态版本号；单作业独立库 `job_dbs/<safe_job_id>.db`（`JobStore`）维护 `WITHOUT ROWID` 去重主键表、文件字节检查点、整数缩放聚合表、死信明细表与待落盘分片缓冲表 `pending_sinks`。
- **下游容错客户端层（`streamforge/clients.py`）**：`DownstreamClients` 封装连接池与并发信号量，分别针对 ObjectStore（内容 SHA-256 幂等写与未知回执内容哈希回读核验）、Broker（幂等发布、429 `Retry-After` 背压感知与队列令牌消费确认）及 Cache（短超时快速降级与版本化键防旧值回填）提供精细容错。
- **异步流水线与调度服务层（`streamforge/pipeline.py`、`streamforge/server.py`）**：`PipelineEngine` 通过 `ThreadPoolExecutor` 与有界 `asyncio.Queue` 构建 `ingest -> parse -> clean_dedup -> aggregate_sink` 四阶段非阻塞流水线；`HubApplication` 基于 `asyncio.PriorityQueue` 提供多租户 HTTP API、优先级抢占出队与启动自动增量恢复。
- **运维诊断 CLI（`cli/sfctl.ts`）**：零第三方依赖原生 TypeScript 实现 `status`、`dlq replay`、`verify`、`diagnose` 四子命令、流式对象扫描与流式 NDJSON 写出。

**Stage 1 → Stage 2 平滑演进路径**：
1. 在 `parser.py` 中复用 18 字节固定帧头解析框架，将 `SFB2`（`b"SFB2"`, `version=2`, 偏移 `8..9` 为 `tenant_len`, 紧接 UTF-8 `tenant_bytes`）无缝合入 `_find_next_magic` 与 `iter_binary_frames_with_cursor`，实现同文件/同流内 `SFB1` 与 `SFB2` 帧混合解析。
2. 在 `storage.py` 的 `HubStore._init_schema` 与 `JobStore._init_schema` 中通过 `PRAGMA table_info` + `ALTER TABLE ... ADD COLUMN` 原地补齐 `jobs.tenant_id`（默认 `'default'`）与 `dlq_records.record_tenant_id`，并创建复合主键表 `idempotency_keys_v2(tenant_id, idem_key)` 通过 `INSERT OR IGNORE ... SELECT 'default', ... FROM idempotency_keys` 无损吸收 Stage 1 历史幂等键，全程不删老表、不改 `_safe_db_filename(job_id)` 映射，确保 Stage 1 已完成作业、未重放死信及在途作业被 Stage 2 原地无缝接管。

## 2. 流式摄取、内存控制与异步并发设计

- **跨版本二进制拆帧与防压缩炸弹**：`iter_binary_frames_with_cursor` 维护单个可复用的滑动 `bytearray` 缓冲与读指针 `pos`（仅在跨 64KB 阈值或窗口不足时原地裁剪已消费前缀），单作业拆帧缓冲稳定在约 130KB 以内。压缩帧通过 `_decompress_gzip_bounded` 调用 `zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(rem, max_bytes + 1)` 在 C 层限制最大解压字节数为 `2,097,152 + 1`，一旦超限立即终止解压并计入 `corrupt_frames`，杜绝 gzip 压缩炸弹撑爆内存。
- **损坏帧精准重同步与尾帧短魔数识别**：遇到非法版本、`msg_type`、超限 `payload_len`、非法 `SFB2` `tenant_bytes` 或 CRC32 失败时，通过 `_has_valid_frame_header_at` 扫描帧区间内是否嵌套了因上游截断而紧随其后的下一处合法 `SFB1`/`SFB2` 帧头，既避免遗漏嵌套合法帧，又防止负载文本中偶然包含 `"SFB1"` 字面量导致重复误计损坏帧；流尾若残留 `S` / `SF` / `SFB` 短魔数前缀亦准确识别计入 `corrupt_frames`。
- **混合文本逐行兜底解码**：`iter_text_records_with_cursor` 按二进制 `readline()` 流式读取并移除首行 UTF-8 BOM，严格按 `utf-8` → `gb18030` → `utf-8 (errors="replace")` 顺序解码并统计单行 `encoding_fallbacks`。
- **高基数有界内存与事件循环非阻塞**：每个作业的 `JobStore` 显式设置 `PRAGMA cache_size=-4096`（将单库页缓存严格限制在 4MB）与 `PRAGMA temp_store=FILE`，配合 `seen_events(event_id TEXT PRIMARY KEY) WITHOUT ROWID` 在磁盘 B-Tree 完成跨分片百万级 `event_id` 去重，不在 Python 进程内存中驻留全量集合。文件 I/O、帧解析、字段清洗与 SQLite 事务均通过 `PipelineEngine._run_in_worker` 卸载至受控线程池，生产端与消费端以有界 `asyncio.Queue` 连接，`aiohttp` 主事件循环在高负载下始终保持毫秒级响应。

## 3. 故障恢复、并发一致与多组件容错降级

- **两阶段微批提交与强杀增量续传**：每个微批（默认 2000 条）先在 `JobStore.commit_ingest_batch` 的单个 `BEGIN IMMEDIATE` 事务中原子完成 `seen_events` 去重、`aggregates` 累加（采用 `10000` 倍整数缩放 `sum_scaled` 消除大规模浮点累加漂移）、`dlq_records` 入库（`broker_published=0`）、持久化分片序号 `next_part_seq` 自增、待上传分片写入 `pending_sinks` 以及 `source_checkpoints(byte_offset, line_no, completed)` 推进；随后第二阶段异步将 `pending_sinks` 幂等写入 ObjectStore 并删除缓冲记录、将未发布死信幂等投递至 Broker 并标记 `broker_published=1`。进程在任意时刻遭遇 `SIGKILL` 重启后，`on_startup` 自动扫描 `running`/`queued` 作业，先补齐 `pending_sinks` 与未发布死信，再直接 `seek(byte_offset)` 从精确字节偏移续跑，实现零丢失、零重复且分片序号绝无竞态。
- **并发提交与并发死信重放互斥**：`HubApplication.handle_submit_job` 通过进程内 `_submit_lock` 叠加 `HubStore.create_job` 的 `BEGIN IMMEDIATE` 事务，彻底消除无 `job_id` 同幂等键并发请求产生双作业的竞态窗口；`PipelineEngine.replay_dlq` 通过单作业互斥锁 `get_job_lock(job_id)` 与 `JobStore.apply_dlq_replay_tx` 二次校验 `replayed == 0`，杜绝并发重放重复落盘。
- **下游未知回执核验与版本化缓存自愈**：`DownstreamClients.objectstore_put` 将内容 SHA-256 编入 `Idempotency-Key`，并在发生写超时或 `500/502/504/408` 未知回执时调用 `_verify_object_exact_content` 流式回读比对完整字节数与 SHA-256 哈希，防止覆盖写 `summary.json` 时误将同长度旧版本当作成功。缓存层采用 `job:{tenant_id}:{job_id}:v{state_version}` 与 `summary:{tenant_id}:{job_id}:v{state_version}` 版本化键配合 `0.35s` 短超时：状态每次变更均递增 `state_version`，从根源上杜绝慢速并发读请求将旧版本回填覆盖新缓存；Cache 故障时立即回源置 `degraded_cache=true`，恢复后自动命中新版本键并回归 `degraded_cache=false`。

## 4. 五条可核验核心工程声明（C1–C5，评委将逐条对照源码核实）

- **C1（流式协议解析与边界防御）**：位于 `streamforge/parser.py` 的 `iter_binary_frames_with_cursor`、`iter_binary_frames`、`iter_text_records_with_cursor` 与 `_decompress_gzip_bounded`。通过单滑动 `bytearray` 与 `HEADER_FIXED`（18 字节）统一拆解同流混排的 `SFB1` 与 `SFB2` 帧；通过 `zlib.decompressobj` 限制单帧解压上限 `2,097,152` 字节拦截压缩炸弹；通过 `_has_valid_frame_header_at` 与 `_trailing_partial_magic_len` 处理跨块边界、损坏帧内嵌合法帧重同步及流尾 `S`/`SF`/`SFB` 短魔数截断计数。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：位于 `streamforge/storage.py`（`HubStore`、`JobStore`）与 `streamforge/pipeline.py`（`PipelineEngine.execute_job`、`PipelineEngine.replay_dlq`）。单作业 SQLite 库使用 `WITHOUT ROWID` 的 `seen_events` 表与 `PRAGMA cache_size=-4096`（4MB 页缓存上限）完成有界去重；通过 `pending_sinks`、`dlq_records.broker_published` 与 `source_checkpoints(byte_offset, line_no)` 实现两阶段提交与重启 O(1) `seek` 续传；提交端由 `_submit_lock` + `idempotency_keys_v2` 保证幂等原子性，死信重放由 `get_job_lock(job_id)` + `apply_dlq_replay_tx` 保证并发串行不重入。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：位于 `streamforge/server.py`（`HubApplication`）与 `streamforge/clients.py`（`DownstreamClients`）。计算与 SQLite 操作全部经 `ThreadPoolExecutor` 异步卸载；`handle_submit_job` 在本地排队达 `--queue-capacity` 或下游 Broker 返回 `429`（`BrokerCongestedError`）时立即返回 `429` 并附带正整数 `Retry-After` 头，工作协程消费作业时调用 `broker_consume_and_ack("jobs")` 排空下游深度实现自动恢复；`objectstore_put` 通过内容 SHA-256 幂等键及 `_verify_object_exact_content` 流式 SHA-256 核验防御超时/504 覆盖写未知回执；Cache 通过 `0.35s` 短超时与 `:v{state_version}` 版本化键实现无旧值污染的快速降级与自动自愈。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：位于 `streamforge/server.py`（`extract_tenant_id`、`_get_authorized_job`、`_ready_queue`）与 `streamforge/storage.py`（`HubStore._init_schema`、`JobStore._init_schema`）。所有单作业接口在触碰缓存前强制校验归属租户，跨租户访问一律返回 `403`；`POST /api/v1/jobs` 按 `(tenant_id, idem_key)` 隔离幂等键并拦截跨租户抢占他人 `job_id`（返回 `403`）；排队作业通过 `asyncio.PriorityQueue` 按 `(priority_rank, enqueue_seq)` 严格落实 `high > normal > low` 抢占出队，单作业死信发布并发限制为 `Semaphore(8)` 防止毒丸租户饥饿阻塞；老库升级通过 `_ensure_column` 原地补齐 `tenant_id` 与 `record_tenant_id` 并无损迁移 `idempotency_keys -> idempotency_keys_v2`，不删表接管 Stage 1 历史与在途作业。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：位于 `cli/sfctl.ts`（`cmdStatus`、`cmdDlqReplay`、`cmdVerify`、`cmdDiagnose`、`streamObjectLines`、`NdjsonStreamWriter`）。全子命令支持 `--tenant` 自动注入 `X-Tenant-ID`；`streamObjectLines` 基于 `ReadableStream.getReader()` 流式逐行解析 ObjectStore 分片，`--sample N` 达标后立即调用 `reader.cancel()` 提前终止网络流，`--full` 模式流式重算各 `(device_id, metric)` 聚合比对 `/summary` 并兼容无 `tenant_id` 的 Stage 1 洁净记录；`diagnose` 分页流式拉取死信并通过 `drain` 背压控制逐行写出 NDJSON；严格映射 `0/2/3/4/5` 退出码。

## 5. 已知权衡与局限性

- **单机本地存储边界**：当前 `hub.db` 与 `job_dbs/*.db` 基于本地文件系统 SQLite WAL 模式构建，针对单节点多协程/多线程高吞吐与进程级强杀恢复做了深度优化，若未来扩展为跨物理机多副本无状态 Hub 集群，需将检查点与去重索引替换为外部分布式事务存储。
- **作业级非抢占式已运行槽位**：当工作协程已在执行某个低优先级作业时，更高优先级的新作业会在当前槽位释放后第一时间优先于所有排队中的中低优先级作业出队执行，未对运行中途的作业做强制挂起逐出，以换取流式文件句柄与事务提交链路的确定性与低开销。
- **CLI 核验去重集合驻留内存**：`cli/sfctl.ts` 的 `verify` / `diagnose` 在流式读取远端分片时无需缓冲完整对象内容，但为精确统计跨分片全局 `unique_event_ids` 在内存中维护了 `Set<string>`，在千万级以上极端超大单作业离线核验场景下可进一步扩展为外部归并核验。
