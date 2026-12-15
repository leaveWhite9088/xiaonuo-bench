# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

系统分为 Python 服务层与 Node 24 原生 TypeScript 运维层：

- `streamforge/parser.py`（模块一）：`SFB1`/`SFB2` 混合二进制帧与混合编码文本的流式摄取，损坏重同步。
- `streamforge/pipeline.py`（模块二）：字段清洗标准化、跨分片幂等去重、聚合、死信（DLQ）与异步作业引擎 `Engine`。
- `streamforge/store.py`（模块二支撑）：基于 SQLite（WAL）的持久化状态存储（作业、去重键、死信、聚合、检查点）。
- `streamforge/components.py`：官方只读 Broker / Cache / ObjectStore 三组件的 HTTP 客户端封装（重试、退避、幂等键）。
- `streamforge/server.py`（模块三）：基于 `aiohttp` 的 Hub 服务，接入上述组件，提供作业接入/查询/摘要/死信重放/恢复/指标/健康检查。
- `cli/sfctl.ts`（模块四）：`status` / `dlq replay` / `verify` / `diagnose`，零依赖、Node 24 直接运行。

Stage 1 → Stage 2 演进设计：

- **协议兼容**：`_HEADER` 仍是 18 字节大端 `>4sBBHHII`；`SFB2` 复用偏移 `8..9` 的保留字段为 `tenant_len`，其后紧跟 UTF-8 `tenant_id`；`SFB1` 与 `SFB2` 允许在同一文件/同一流中交替出现。
- **多租户**：作业、死信、缓存键、CLI 调用均携带 `tenant_id`；HTTP 层以 `X-Tenant-ID`（或 `POST` 体内 `tenant_id`）解析租户，越权一律 `403/404`。
- **优先级调度**：`AppState` 用 `asyncio.PriorityQueue`，按 `high(0) > normal(1) > low(2)`、同优先级以单调计数器保证先来先服务。
- **老库在线无损升级**：`StateStore._migrate()` 通过 `PRAGMA table_info` 探测后 `ALTER TABLE ... ADD COLUMN` 增量补列，绝不删表/重建；启动时 `reset_incomplete_jobs()` 将 `running` 复位为 `queued` 并全部重新入队接管。

## 2. 流式摄取、内存控制与异步并发设计

- **二进制流式拆帧**（`parser.py::_iter_binary_frames_impl`）：仅保留一个随 `chunk_size` 增长的滑动 `bytearray` 缓冲与绝对偏移 `base`，从不 `read()` 全文件。`_find_magic` 定位最早的 `SFB1`/`SFB2` magic，丢弃其前噪声（保留尾部至多 3 字节可能的 magic 前缀）。
- **SFB1/SFB2 分支**：解析 18 字节头后，`SFB1` 要求 `version==1`、`tenant_id="default"`；`SFB2` 要求 `version==2`、`1<=tenant_len<=64`、`tenant_bytes` 为合法 UTF-8 且匹配 `^[A-Za-z0-9._-]{1,64}$`。`frame_len = 18 + tenant_len + payload_len + 4`，CRC 为 `zlib.crc32(frame[0:18+tenant_len+payload_len])`。
- **损坏重同步**：版本/magic/msg_type 非法、`payload_len>65536`、`tenant` 非法、CRC 失败、尾帧截断、解压超限，均 `corrupt_frames += 1` 并**只前移 1 字节**重同步到下一处合法 magic，绝不抛未捕获异常；流尾若残留 1..3 字节且为某 magic 的短前缀，同样计一个 `corrupt_frames`（避免漏计截断帧）。
- **有界解压**（`_safe_decompress`）：`zlib.decompressobj(16+MAX_WBITS)` 以 `MAX_DECOMPRESSED+1 = 2,097,152+1` 为上限解压，超限或 `unconsumed_tail` 判为协议违规（损坏帧），杜绝压缩炸弹。
- **文本兜底**（`_iter_raw_lines` / `_decode_line`）：按 `\n` 流式切行，逐行 `utf-8 strict → gb18030 strict → utf-8 replace`，每次回退累计 `encoding_fallbacks`；空行/`#` 注释跳过。
- **异步非阻塞**：服务端在单个事件循环内运行；CPU 解析虽为同步实现，但按 `FLUSH_EVERY=4000` 分批，批次之间 `await` 对象存储/消息写入，避免长时间独占事件循环；worker 池并发度 = `--max-concurrency`。

## 3. 故障恢复、并发一致与多组件容错降级

- **检查点与零丢失零重复**：每个源文件的绝对已处理条数写入 `checkpoints`；去重键写入 `dedup(job_id,event_id)` 主键表；批次提交 `commit_batch` 在**同一个短事务**内完成“去重插入 + 聚合 upsert + 计数器更新 + 检查点更新 + 死信落库”，事务内不跨 `await`。对象存储按确定性编号 `jobs/{job_id}/clean/part-{n:05d}.ndjson` 写入，`n` 由 `jobs.next_part` 单调推进，重放时内容与编号稳定。
- **幂等提交**：`Idempotency-Key` 按 `(tenant, idempotency_key)` 维度生效，并由 SQLite 局部唯一索引 `uniq_jobs_tenant_idem ... WHERE idempotency_key IS NOT NULL` 在数据库层兜底并发竞态：并发同键提交时后者唯一约束失败，回读既存作业返回，杜绝双建。
- **对象写入幂等**：每次 PUT 的幂等键 = `sha256(job_id + key + sha256(data))`，内容不同则键不同；相同内容重试幂等。
- **死信重放防竞态**：`replay` 在 `Engine.job_lock(job_id)`（`asyncio.Lock`）内串行执行，逐行 `replayed` 标记、`replay_attempts` 计数；重复重放的行计入 `skipped_already_replayed`，不重复落盘。
- **下游瞬时故障/未知回执**：`components.py` 对 429/503/超时做指数退避重试；Broker 发布使用 `Idempotency-Key`，写超时未知回执由幂等键保证不重复；死信同时**本地持久化**于 `dlq` 表，Broker 副本降级可容忍。
- **缓存降级自愈**：`CacheClient` 采用 0.6s 短超时快速失败；缓存不可用时健康检查 `status=degraded`、作业详情的 `degraded_cache=true`，服务回退查库；缓存恢复后探测成功即 `degraded_cache=false` 自愈。**为避免“缓存非版本化旧值回填”风险，作业/摘要读取始终以数据库为权威来源**，缓存仅用于可用性探测与对外加速写入，不直接回读缓存内容。

## 4. 五条可核验核心工程声明（C1–C5，评委将逐条对照源码核实）

- **C1（流式协议解析与边界防御）**：实现于 `streamforge/parser.py::_iter_binary_frames_impl`（及 `iter_binary_frames`）。使用单一滑动 `bytearray` 与 `base` 偏移流式拆帧，`_HEADER=struct.Struct(">4sBBHHII")`，按 magic 分支 `SFB1(version==1)`/`SFB2(version==2, tenant_len∈[1,64], tenant 正则校验)`，校验 `msg_type∈{1,2,3}`、`payload_len<=65536`、`zlib.crc32`；任一异常仅 `corrupt_frames+=1` 并**逐字节**重同步，尾帧截断/超短 magic 前缀也计入损坏；`_safe_decompress` 以 `2,097,152+1` 上限有界解压防压缩炸弹；文本侧 `_decode_line` 做 `utf-8→gb18030→utf-8 replace` 逐行兜底。内存占用与文件大小无关，仅与 `chunk_size` 相关。

- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：检查点存于 SQLite 表 `checkpoints(job_id,source_file,processed_records,...)`，持久化去重键存于 `dedup(job_id,event_id)` 主键表；`store.py::commit_batch` 在同一短事务内原子提交去重/聚合/计数/检查点/死信。进程重启时 `server.py::_on_startup` 调 `store.reset_incomplete_jobs()`（`running→queued`）并全部重新入队，`Engine._process_file` 用 `store.get_processed` 跳过已处理前缀，配合确定性 part 编号与内容哈希幂等键实现零丢失/零重复。并发保护：`Engine.job_lock` 串行化同一作业；`Idempotency-Key` 结合 DB 部分唯一索引 `uniq_jobs_tenant_idem` 防并发双建；`replay` 在锁内进行并以 `replayed` 标记防重复重放。去重以事件级主键集合（`Set`/SQLite）判定，不受单批规模限制。

- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：`server.py` 使用 `aiohttp`，作业由 `AppState.worker` 池（数量 = `--max-concurrency`）异步消费；提交队列满（`queue.qsize() >= queue_capacity`）返回 `429 + Retry-After`，下游 `DownstreamThrottled` 触发 `on_pressure` 冷却并对外返回 `503 + Retry-After`。`components.py` 对 429/503/超时指数退避重试；对象/Broker 写均带 `Idempotency-Key`（内容哈希）保证超时未知回执下不重复；`CacheClient` 0.6s 快速失败，缓存不可用时降级查库并置 `degraded_cache=true`，恢复后自愈为 `false`。

- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：租户边界由 `server.py::_tenant_of` 解析 `X-Tenant-ID`/体内 `tenant_id`（不一致 `422`、非法 `422`），`_load_owned_job` 对跨租户一律返回 `404`（列表按 `tenant` 过滤、返回 `tenant_id`、缓存不泄露跨租户内容）；`pipeline.py::_valid_tenant` 决定洁净记录 `tenant_id`（SFB2 取帧头，SFB1/文本取原记录合法值否则取作业租户）。优先级调度由 `AppState.schedule` 将 `(rank, counter, job_id)` 入 `asyncio.PriorityQueue`，`rank` 依 `high<nomal<low` 排序、同优先级 FIFO。老库升级由 `store.py::_migrate` 用 `PRAGMA table_info` 探测后 `ALTER TABLE ADD COLUMN tenant/priority/next_part`（不删表、不重建，历史行默认 `'default'`），启动时 `reset_incomplete_jobs` 接管 `queued/running` 在途作业；Stage 1 遗留洁净记录可不含 `tenant_id` 仍合法。

- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：`cli/sfctl.ts` 全手写参数解析（未知参数/非法取值 → 退出码 2）；`verify` 通过 `scanCleanObjects` 以 `fetch` 流式响应体 + `TextDecoder` 跨块按行切分消费对象（不整包缓冲），支持默认/`--sample N` 抽样/`--full` 全量三种模式，校验守恒、去重、损坏行、缺失对象、唯一计数与聚合（容差 1e-3）；`diagnose` 用 `makeLineSink` 以 `createWriteStream`/stdout 逐行输出 NDJSON（header→device_summary→dlq_record→anomaly→footer）；各子命令支持 `--tenant` 并自动附带 `X-Tenant-ID`；退出码映射为 0 成功/一致、2 参数错误、3 `status` 降级、4 网络或 HTTP 异常（含跨租户 `403/404`）、5 `verify` 不一致。

## 5. 已知权衡与局限性

- **优先级只对“排队中”作业排序**，不抢占正在运行的作业（运行中作业会占用一个 worker 直至完成）；当 worker 满载时高优先级作业会在槽位释放后优先出队，但不会中断已运行的低优先级作业。
- **单 Hub 进程独占一个 `state_dir`**：依赖 SQLite `WAL` 与进程内 `asyncio.Lock` 保证一致；不支持多个 Hub 进程同时挂载同一 `state_dir` 的分布式写（不在本契约范围内）。
- **缓存用于加速与可用性探测，不作为读权威**：为避免跨版本/非版本化旧值回填导致的数据陈旧，作业与摘要读取始终回源数据库，缓存只写不直接回读；因此缓存“加速”收益有限但换取强一致与安全。
- **CLI 唯一性校验在内存中维护 `Set<event_id>`**：`verify`/`diagnose` 处理超大规模作业时内存随有效记录数线性增长（对象体仍流式处理，不整包缓冲）。
- **对象写入幂等依赖组件对 `Idempotency-Key` 的语义**；若组件在超时后既未落盘又未幂等，需依赖重试补齐，极端情况下由上层重放兜底。
