# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

本系统围绕“协议解析—状态持久化—异步流水线—多组件服务化—独立运维 CLI”五层解耦架构实现，兼顾 Stage 1 稳定基座与 Stage 2 无损在线演进：

- **Python 服务端分层（`streamforge/`）**：
  - `streamforge/parser.py`：负责 `.sfb` 二进制帧流（`SFB1`/`SFB2`）、混合编码文本日志（`.log`/`.txt`/`.ndjson`）以及多源目录确定性展开的纯流式解析。
  - `streamforge/storage.py`：基于 SQLite WAL 构建的 `StateStore` 持久化引擎，承担作业元数据、租户级幂等键、文件字节/行偏移检查点、高基数有界去重表（`seen_events`）、实时聚合表（`job_aggregates`）、死信表（`dlq_records`）以及写前 Outbox 队列（`pending_sinks`）的 ACID 原子落账。
  - `streamforge/clients.py`：封装官方只读 `BrokerClient`、`CacheClient`、`ObjectStoreClient`，集中治理退避重试、写超时/504 未知回执精确哈希核验、背压传导与缓存短超时熔断自愈。
  - `streamforge/pipeline.py`：实现字段清洗标准化函数 `clean_record`、四阶段指标 `StageMetrics` 及有界多阶段异步执行器 `JobPipelineExecutor`（含强杀 Outbox 优先恢复与并发互斥死信重放）。
  - `streamforge/server.py`：基于 `aiohttp.web` 实现完整 HTTP 接入层 `StreamForgeHub`、按键异步互斥锁池 `KeyedLockPool`、优先级调度器 `JobScheduler` 与启动自动接管恢复。
- **Node 24 原生 TypeScript 运维工具（`cli/sfctl.ts`）**：
  - 零外部依赖、零编译步骤，直接由 Node 24 执行，实现 `status`、`dlq replay`、`verify`、`diagnose` 四大子命令与 `0/2/3/4/5` 统一退出码。
- **Stage 1 → Stage 2 平滑演进路径**：
  - Stage 1 预留 `PRAGMA user_version` 版本标记与优先级调度队列；
  - Stage 2 在 `parser.py` 增量扩展 `SFB2` 帧头（`tenant_len` + `tenant_bytes` + 扩展标志位）并与 `SFB1` 同流共存；
  - 在 `storage.py` 通过启动期原地表结构探测（`PRAGMA table_info`）原地执行 `ALTER TABLE jobs ADD COLUMN tenant_id DEFAULT 'default'` 与 `idempotency_keys` 复合主键无损迁移，不删库不丢表；
  - 在 `server.py`、`pipeline.py` 与 `cli/sfctl.ts` 全链路落实 `X-Tenant-ID` / `tenant_id` 边界隔离、租户命名空间版本缓存键及 `--tenant` 运维透传。

---

## 2. 流式摄取、内存控制与异步并发设计

- **`SFB1`/`SFB2` 跨版本流式拆帧与容错重同步**：
  - `streamforge/parser.py` 的 `_iter_binary_frames_core` 以固定分块 `chunk_size`（默认 64 KiB）增量读入 `bytearray` 滑动缓冲，使用 `_find_next_magic` 定位最早出现的 `b"SFB1"` 或 `b"SFB2"`，利用 `struct.Struct(">4sBBHHII")` 零拷贝解包 18 字节固定头，并以 `memoryview` 计算 CRC32（释放视图后再裁剪缓冲）。
  - 遇到非法版本、非法 `msg_type`、越界 `payload_len > 65536`、`SFB2` 非法 `tenant_len`（不在 `[1, 64]`）或非法 UTF-8/字符集租户名、CRC32 失败、流尾截断半帧，以及 EOF 处残余短魔数前缀（`_trailing_magic_prefix_len` 检测 `b"S"`/`b"SF"`/`b"SFB"` 且通过 `in_corrupt_tail` 避免与截断帧重复计数）时，均计入 `corrupt_frames += 1` 并按 1 字节步进向后重同步至下一合法帧起点。
  - gzip 解压通过 `_decompress_gzip_bounded` 基于 `zlib.decompressobj(16 + zlib.MAX_WBITS)` 显式传递 `max_length` 硬上限（`MAX_DECOMPRESSED_BYTES = 2,097,152`），从 C 层阻止压缩炸弹内存膨胀；超限记为 `corrupt_frames += 1` 并跳过，合法帧内压缩流损坏则产出 `ERR_BAD_PAYLOAD` 交下游入 DLQ。
- **混合编码逐行兜底**：
  - `_iter_text_records_core` 以二进制逐行流式读取，严格按 `UTF-8` → `GB18030` → `UTF-8(errors="replace")` 顺序解码并累加 `encoding_fallbacks`；跳过空行与 `#` 注释行；支持 `{` 开头 JSON 与手写状态机 `parse_kv_line`（支持双引号含空格与转义字符）解析。
- **高基数有界内存与非阻塞事件循环**：
  - 去重状态完全落入 SQLite `seen_events(job_id, event_id) WITHOUT ROWID`（配置 `PRAGMA cache_size = -16000` 与 `PRAGMA temp_store = FILE`），内存占用不随 `event_id` 基数线性增长。
  - 文件读取与清洗由 `_FileBatchReader` 每次仅处理最多 `BATCH_SIZE = 1000` 条记录并在 `asyncio.to_thread` 中执行；SQLite 写入独占单线程 `ThreadPoolExecutor(max_workers=1)`，并发查询使用 WAL 只读线程池 `ThreadPoolExecutor(max_workers=4)`，避免阻塞 `asyncio` 主事件循环。
  - `JobPipelineExecutor.run_job` 使用有界队列 `commit_q` 与 `sink_q`（容量 `max(4, eff_conc * 2)`）串联摄取/解析、有序原子提交与并发落盘阶段，并挂载 `_on_stage_done` 快速失败联动取消回调防止异常死锁。

---

## 3. 故障恢复、并发一致与多组件容错降级

- **Write-Ahead Outbox 原子检查点与强杀零丢失零重复恢复**：
  - `StateStore._commit_batch_sync` 在单个 `BEGIN IMMEDIATE` 事务内原子完成：`seen_events` 去重、`job_aggregates` 累加、`dlq_records`（`broker_published=0`）入库、单调唯一 `next_part_seq` 分配（彻底消除多文件并发强杀下的分片序号竞态）、gzip 压缩 NDJSON 写入 `pending_sinks` Outbox、账目计数与 `state_version` 递增，以及 `job_files.current_offset`/`completed` 推进。
  - 服务进程在任意时刻被强杀重启后，`StreamForgeHub.startup` 自动扫描 `status IN ('queued', 'running')` 作业重新入队；`JobPipelineExecutor.run_job` 优先执行 `flush_outbox` 将已提交但尚未落盘的 `pending_sinks` 幂等上传至 ObjectStore 并将 `broker_published=0` 的死信幂等发布至 Broker，随后从 `job_files.current_offset` 精确续读，保证零丢失、零重复、零孤儿分片与账目守恒。
- **并发提交与并发死信重放防竞态**：
  - `POST /api/v1/jobs` 通过 `KeyedLockPool.acquire_many` 对 `(tenant_id, idem_key)` 与 `job_id` 按字典序加异步互斥锁，消除无 `job_id` 同幂等键并发提交的检查-创建竞态窗口，并辅以 SQLite 复合主键 `PRIMARY KEY (tenant_id, idem_key)` 兜底。
  - `JobPipelineExecutor.replay_dlq` 受每作业 `asyncio.Lock` 串行保护，并在 `StateStore._commit_dlq_replay_sync` 事务内执行 `UPDATE dlq_records ... WHERE job_id = ? AND dlq_id = ? AND replayed = 0` 条件更新，确保并发重复重放零重复落盘且自动覆盖更新 `summary.json`。
- **下游未知回执核验、背压传导与缓存降级自愈**：
  - `ObjectStoreClient.put_object` 以内容 SHA-256 构造 `Idempotency-Key`（覆盖写 `summary.json` 时新内容产生新键，同内容重试保持幂等）；遇 HTTP `504`、超时或连接中断等未知回执时，调用 `_verify_object_exact_sha256` 流式回读对象并比对精确字节长度与 SHA-256，杜绝仅比长度导致覆盖写旧版本误判。
  - `POST /api/v1/jobs` 本地队列满或 `BrokerClient.publish(..., propagate_429=True)` 收到 Broker `429` 时立即返回 `429` 并附正整数 `Retry-After` 响应头。
  - `CacheClient` 采用 `0.35s` 短超时与 `0.5s` 冷却期的单飞半开探测熔断器，故障时零阻塞回源返回 `200` 与 `degraded_cache: true`，`/health` 或冷却期后探测成功即自动自愈；所有缓存键采用租户+版本化格式 `t:{tenant_id}:job:{job_id}:v{ver}` / `t:{tenant_id}:summary:{job_id}:v{ver}`，彻底杜绝跨租户命中与并发旧值回填。

---

## 4. 五条可核验核心工程声明（C1–C5）

- **C1（流式协议解析与边界防御）**：在 `streamforge/parser.py` 中通过 `iter_binary_frames` / `_iter_binary_frames_core` 实现 `SFB1` 与 `SFB2` 混合流式拆帧（产出 `protocol_version`、`tenant_id`、`flags`），通过 `_find_next_magic` 与 `_trailing_magic_prefix_len` 处理跨块魔数切分、1 字节步进损坏重同步与流尾短魔数前缀计数，通过 `_decompress_gzip_bounded` 强制限制单帧解压上限 `MAX_DECOMPRESSED_BYTES = 2,097,152` 字节；通过 `iter_text_records` / `_iter_text_records_core` 与 `parse_kv_line` 实现 UTF-8 → GB18030 → replace 逐行兜底与带引号 KV 解析。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：在 `streamforge/storage.py` 的 `StateStore`（`state_dir/hub.db`，SQLite WAL，`PRAGMA cache_size = -16000`）中以 `seen_events(job_id, event_id) WITHOUT ROWID` 实现高基数有界去重，以 `_commit_batch_sync` 单事务原子提交去重、单调 `next_part_seq`、`pending_sinks` Outbox、`job_aggregates`、`dlq_records` 与 `job_files` 偏移检查点；`StreamForgeHub.startup` 自动恢复未完成作业并经 `JobPipelineExecutor.flush_outbox` 先刷 Outbox 再增量续跑；`server.py` 中 `KeyedLockPool` 保护并发同幂等键提交，`pipeline.py` 中 `JobPipelineExecutor.replay_dlq` 配合 `_commit_dlq_replay_sync` 的 `replayed = 0` 条件更新防止并发死信重放竞态。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：在 `streamforge/server.py` 与 `streamforge/pipeline.py` 中将文件读取/清洗放入 `asyncio.to_thread`、将 SQLite 读写分离至独立写线程与 WAL 读线程池以保持事件循环非阻塞；`handle_create_job` 在本地队列满或 `BrokerClient.publish(..., propagate_429=True)` 触发 `BackpressureError` 时返回 `429` + 正整数 `Retry-After`；`streamforge/clients.py` 中 `ObjectStoreClient.put_object` 绑定内容 SHA-256 幂等键并在 504/超时未知回执时经 `_verify_object_exact_sha256` 校验精确长度与 SHA-256；`CacheClient` 以 0.35s 短超时单飞熔断实现快速降级（`degraded_cache: true`）与自愈，并配合 `t:{tenant_id}:job:{job_id}:v{ver}` 版本化键消除旧值回填。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：在 `streamforge/server.py` 中由 `resolve_tenant_id` 校验 `X-Tenant-ID` 与请求体 `tenant_id` 一致性，对作业详情/汇总/死信/重放/恢复与跨租户 `job_id` 占用全部返回 `403` 拒绝，`GET /api/v1/jobs` 严格按租户过滤，缓存访问前先验归属租户并隔离键空间；`JobScheduler` 基于 `asyncio.PriorityQueue` 按 `PRIORITY_RANK`（`high=0 < normal=1 < low=2`）与单调序号实现优先级抢占与同级 FIFO；`StateStore._init_sync` 检测 Stage 1 老库列结构后原地执行 `ALTER TABLE jobs ADD COLUMN tenant_id DEFAULT 'default'` 与 `idempotency_keys` 复合主键迁表并递增 `PRAGMA user_version = 2`，不删老库且自动接管 Stage 1 在途作业。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：在 `cli/sfctl.ts` 中原生运行于 Node 24（零外部依赖），通过 `Readable.fromWeb` + `readline` 实现 `streamObjectLines` 流式消费 ObjectStore 分片，支持 `verify` 的默认全量唯一计数、抽样 `--sample N` 达上限即 `AbortController.abort()` 提前终止拉取及 `--full` 流式聚合误差（`1e-3`）核验（同时兼容 Stage 1 无 `tenant_id` 与 Stage 2 含 `tenant_id` 洁净记录）；`diagnose` 通过 `writeStreamLine` 与分页拉取 DLQ 实现背压感知流式 NDJSON 输出；全子命令支持 `--tenant` 透传 `X-Tenant-ID` 请求头并严格映射 `0/2/3/4/5` 退出码。

---

## 5. 已知权衡与局限性

1. **单进程状态归属假设**：内存版本与租户镜像（`StateStore._job_versions` / `_job_tenants`）及 `KeyedLockPool` / `_replay_locks` 面向单实例 Hub 进程设计；若未来扩展为多副本水平部署，需将锁与版本缓存协调迁移至外部分布式存储。
2. **CLI 内存与全量去重核验权衡**：`cli/sfctl.ts` 的 `verify` 与 `diagnose` 在对象读取和报告写入端均已流式化，但为检测跨分片重复 `event_id` 仍在进程内维护 `Set<string>`；面对千万级以上单作业超大规模核验时，可进一步替换为外部排序或本地临时索引。
3. **优先级调度边界**：当前 `JobScheduler` 在工作槽位释放时按 `high > normal > low` 抢占出队，不中断已在执行中的低优先级作业，以避免中途取消带来的额外重做开销。
