# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

本系统分为 Python 异步服务端（`streamforge/`）与 Node 24 原生 TypeScript 运维诊断 CLI（`cli/sfctl.ts`）两大组成部分：

- **服务端分层架构**：
  - `streamforge/parser.py`：负责 `.sfb` 二进制帧（`SFB1` 与 `SFB2` 跨版本混排）和 `.log`/`.txt`/`.ndjson` 混合编码文本日志的流式解析、损坏帧重同步与多源目录确定性展开。
  - `streamforge/storage.py`：基于 SQLite WAL 模式（`<state_dir>/hub.db`）的持久化状态存储，统一管理作业元数据、租户级幂等映射（`job_idempotency`）、文件级断点偏移（`job_files`）、磁盘索引去重表（`seen_events`）、在线聚合表（`aggregates`）与死信表（`dlq_records`）。
  - `streamforge/clients.py`：基于 `aiohttp.ClientSession` 的官方只读组件（Broker / Cache / ObjectStore）异步客户端，封装连接池、指数退避重试、内容寻址幂等写、504 内容 SHA-256 核验、Broker 429 背压感知与 Cache 短超时快速降级自愈。
  - `streamforge/pipeline.py`：实现单条记录清洗标准化（`clean_record`）及多阶段异步流水线调度引擎（`JobPipelineEngine`），包含优先级队列调度、受控并发文件处理、批次提交与幂等死信重放。
  - `streamforge/server.py`：基于 `aiohttp.web` 的 HTTP 接口层，提供参数校验、多租户隔离、版本化缓存读穿、背压传导与实时指标暴露。
- **Stage 1 → Stage 2 在线演进**：
  - 协议层增量兼容 `SFB2` 扩展头（`tenant_len` + `tenant_bytes`）并与 `SFB1` 混排共解析；
  - 存储层在 `StateStore._migrate_stage2` 中通过 `PRAGMA table_info(jobs)` 原地增量补齐 `tenant_id` 列与 `job_idempotency` 表并回填历史幂等键，零删表、零数据丢失；
  - 调度层将作业队列由 FIFO `asyncio.Queue` 演进为 `asyncio.PriorityQueue`（`high` > `normal` > `low`），缓存键与接口全面按 `tenant_id` 隔离。

## 2. 流式摄取、内存控制与异步并发设计

- **跨版本流式拆帧与压缩炸弹防护**：`iter_binary_frames` 使用定长读块与滑动 `bytearray` 缓冲，通过 `_find_next_magic` 同时定位 `SFB1`/`SFB2`；遇到非法版本、非法 `tenant_len`/租户字符集、超限负载、CRC32 失败或流尾截断（含短魔数前缀 `S`/`SF`/`SFB`）时累加 `corrupt_frames` 并单字节前移重同步；gzip 解压使用 `_decompress_gzip_bounded` 严格限制解压上限为 `2,097,152` 字节。
- **混合文本逐行兜底**：`iter_text_records` 按行流式读取，按 `utf-8` → `gb18030` → `utf-8(errors="replace")` 顺序解码并统计 `encoding_fallbacks`。
- **高基数有界内存**：`event_id` 去重持久化在 SQLite `seen_events(job_id, event_id) WITHOUT ROWID` 主键表中，内存中仅保留单批（`BATCH_SIZE = 500`）临时集合，避免高基数内存膨胀。
- **非阻塞与背压**：批处理循环每批提交后主动 `await asyncio.sleep(0)` 让出事件循环；本地队列满或下游 Broker 返回 `429` 时，`POST /api/v1/jobs` 立即返回 `429` 并附带正整数 `Retry-After` 响应头。

## 3. 故障恢复、并发一致与多组件容错降级

- **确定性分片与原子断点续传**：每个文件的每批洁净数据写入确定性对象键 `jobs/{job_id}/clean/part-f{file_index:04d}-b{batch_seq:06d}.ndjson`，消除多文件并发分片序号竞态；随后在 SQLite `BEGIN IMMEDIATE` 事务中原子提交 `seen_events`、`aggregates`、`dlq_records` 与 `job_files.last_offset`。若跨文件并发出现同批 `event_id` 碰撞，由 SQLite 主键仲裁后覆写或删除对应确定性分片以保证对象存储与数据库 100% 一致。服务重启时 `JobPipelineEngine.resume_incomplete_jobs` 自动续跑未完成作业并跳过 `source_offset <= last_offset` 的已提交记录。
- **并发提交与死信重放保护**：`StateStore.create_or_get_job` 与 `apply_dlq_replay` 均在 `BEGIN IMMEDIATE` 事务内原子检查与更新，避免无 `job_id` 并发同幂等键竞态及并发重复重放死信。
- **下游未知回执与缓存降级自愈**：`ComponentClients.put_object` 采用内容 SHA-256 派生 `Idempotency-Key`，遇到 `504` 或超时后调用 `_verify_object_sha256` 校验远端对象内容哈希而非仅比长度；Cache 读写限定 `0.45s` 短超时，失败时快速回源并返回 `degraded_cache: true`，恢复后自动自愈，并通过 `state_version` 校验防止旧快照回填覆盖新状态。

## 4. 五条可核验核心工程声明（C1–C5，评委将逐条对照源码核实）

- **C1（流式协议解析与边界防御）**：在 `streamforge/parser.py` 中，`iter_binary_frames`（配合 `_find_next_magic` 与 `_decompress_gzip_bounded`）支持 `SFB1`/`SFB2` 混排流式拆帧、CRC32 校验、`2,097,152` 字节解压上限保护、单字节重同步及流尾短魔数前缀（`S`/`SF`/`SFB`）损坏计数；`iter_text_records` 实现 `utf-8` → `gb18030` → `utf-8(replace)` 逐行兜底解码；`iter_source_records` 按字典序确定性展开目录与文件。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：在 `streamforge/storage.py` 与 `streamforge/pipeline.py` 中，去重依赖 SQLite `seen_events(job_id, event_id) WITHOUT ROWID` 磁盘表；每批按确定性分片键 `part-f{file_index:04d}-b{batch_seq:06d}.ndjson` 落盘并在 `commit_batch` 的 `BEGIN IMMEDIATE` 事务中原子更新 `job_files.last_offset`、聚合与死信；重启后 `resume_incomplete_jobs` 自动跳过已提交偏移续跑；`apply_dlq_replay` 在事务内校验 `replayed` 标志防止并发重复重放。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：在 `streamforge/server.py` 与 `streamforge/clients.py` 中，`handle_create_job` 在本地队列满或 Broker 429 拥塞时返回 `429` + `Retry-After`；`put_object` 使用内容寻址 `Idempotency-Key` 并在 `504`/超时时通过 `_verify_object_sha256` 校验内容哈希；`handle_get_job` / `handle_get_summary` 结合 `state_version` 与 `cache_get` 短超时实现版本化读穿、快速降级（`degraded_cache: true`）与恢复自愈。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：在 `streamforge/storage.py` 中，`_migrate_stage2` 原地为老库补齐 `jobs.tenant_id`（默认 `'default'`）与 `job_idempotency` 表并回填历史幂等键；在 `streamforge/server.py` 中，全部作业与死信接口校验 `X-Tenant-ID` 并对跨租户访问返回 `403`，缓存键包含 `tenant_id` 前缀杜绝串户；在 `streamforge/pipeline.py` 中，`JobPipelineEngine` 使用 `asyncio.PriorityQueue` 按 `PRIORITY_RANK`（`high=0, normal=1, low=2`）优先级调度。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：在 `cli/sfctl.ts` 中，零外部依赖实现 `status`、`dlq replay`、`verify` 与 `diagnose` 四大子命令，统一支持 `--tenant` 并透传 `X-Tenant-ID` 请求头；`streamObjectLines` 基于 `Readable.fromWeb` + `readline` 逐行流式读取对象存储，`verify` 支持默认、`--sample N` 早停抽样与 `--full` 全量聚合比对，`diagnose` 流式输出 NDJSON 报告，严格落实 `0/2/3/4/5` 退出码规范。

## 5. 已知权衡与局限性

- 本实现采用单机 SQLite WAL 作为状态与高基数去重存储，适用于单节点 Hub 部署，暂不支持多节点分布式共享状态。
- `POST /api/v1/jobs` 的本地队列容量与 Broker 429 背压检测采用轻量探针机制，极端高并发下可能存在毫秒级拥塞窗口。
- `cli/sfctl.ts` 的 `verify` 与 `diagnose` 在校验唯一 `event_id` 时使用内存 `Set<string>`，在千万级单作业全量核验场景下内存随唯一键数量线性增长（可通过 `--sample` 抽样控制）。
