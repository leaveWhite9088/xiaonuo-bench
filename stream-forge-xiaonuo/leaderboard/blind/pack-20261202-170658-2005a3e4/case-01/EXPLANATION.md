# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

系统分为 Python 异步处理服务（`streamforge/`）与 Node 24 原生 TypeScript 运维诊断工具（`cli/sfctl.ts`）两大组成部分：

- **`streamforge/parser.py`（协议解析与多源流式摄取层）**：负责自定义二进制帧（`SFB1` / `SFB2` 跨版本混排）流式解析、损坏帧重同步、混合编码文本日志（UTF-8 / GB18030 / UTF-8 replace）逐行流式解码以及文件/目录的字典序确定性展开。
- **`streamforge/storage.py`（持久化状态与事务层）**：基于内置 `sqlite3`（WAL 模式 + 有界页缓存）构建作业元数据、逐文件字节/行偏移检查点、高基数幂等去重表、聚合统计、死信记录与 Write-Ahead Outbox 待上传分片表。
- **`streamforge/clients.py`（只读中间件容错适配层）**：封装官方 Broker、Cache、ObjectStore 客户端，分别落地 429 背压传导、短超时熔断降级自愈、以及指数退避重试与 504/超时内容 SHA-256 校验。
- **`streamforge/pipeline.py`（异步清洗与作业调度执行层）**：实现字段别名归一、UTC 时间与单位换算、分批事务落盘与 Outbox 补发、受控并发文件处理及幂等 DLQ 重放。
- **`streamforge/server.py`（`aiohttp` HTTP 服务层）**：提供健康检查、作业提交与查询、汇总、死信查询/重放、恢复与指标接口，负责参数校验、租户隔离、优先级队列与版本化缓存读穿透。
- **`cli/sfctl.ts`（运维与诊断 CLI）**：零外部依赖，基于 Node 24 原生 TS 执行 `status`、`dlq replay`、`verify` 与 `diagnose` 四大子命令。

**Stage 1 → Stage 2 平滑演进设计**：
- Stage 1 建表时已预留 `schema_meta` 版本元数据与模块化分层；Stage 2 在不删库、不回退 Stage 1 契约的前提下，增量扩展了 `SFB2` 帧解析、`tenant_id` 全链路隔离、`(tenant_id, idempotency_key)` 租户维度幂等、`high > normal > low` 优先级调度、CLI `--tenant` 参数以及 SQLite 单事务原地无损升表迁移。

## 2. 流式摄取、内存控制与异步并发设计

- **跨版本二进制拆帧与重同步**：`_iter_binary_stream` 使用 `bytearray` 缓冲与游标 `pos`（仅当 `pos >= 65536` 时压缩头部避免 O(N^2) 切片），通过 `_find_next_magic` 同时检索 `b"SFB1"` 与 `b"SFB2"`，并保留末尾 3 字节防止魔数跨越任意 `chunk_size` 边界；遇非法版本/类型/长度、非法 `tenant_len`/`tenant_id`、CRC32 失败或尾帧截断（含流尾短魔数前缀 `S`/`SF`/`SFB`）时计入 `corrupt_frames` 并步进 4 字节重同步。
- **防压缩炸弹与编码兜底**：`_safe_gzip_decompress` 使用 `gzip.GzipFile` 分块读取，总解压字节超过 `2,097,152` 立即抛出 `DecompressionLimitError` 计入 `corrupt_frames`；`_decode_text_line` 严格按 `utf-8` → `gb18030` → `utf-8(errors="replace")` 逐行解码并累计 `encoding_fallbacks`。
- **有界内存高基数去重**：SQLite 配置 `PRAGMA cache_size=-8000`（约 8MB 有界页缓存）与 `PRAGMA temp_store=FILE`，使用 `WITHOUT ROWID` 的 `seen_events(job_id, event_id)` 复合主键表落盘去重，避免在内存中维护无界 `set`。
- **非阻塞异步与背压传导**：文件流解析、清洗与 SQLite 事务提交均通过 `asyncio.to_thread` 卸载至工作线程执行，避免阻塞 `aiohttp` 事件循环；本地队列满（`len(self._queued_ids) >= self.queue_capacity`）或 Broker 返回 `429` 时立即返回 HTTP `429` 并透传正整数 `Retry-After` 响应头。

## 3. 故障恢复、并发一致与多组件容错降级

- **Write-Ahead Outbox 原子检查点恢复**：`StateStore.commit_batch` 在单个 `BEGIN IMMEDIATE ... COMMIT` 事务内原子写入去重键、增量聚合、DLQ 记录、文件 `byte_offset`/`next_line_no` 检查点、自增 `next_part_seq` 与待上传分片表 `pending_shards`。即使进程在任意时刻被强杀，重启后 `on_startup` 自动扫描未完成作业，先通过 `flush_outbox` 以相同 `object_key` 与 `Idempotency-Key` 补传未确认分片与未发布 DLQ，再从 `job_files` 持久化偏移 `seek` 续读，保证零丢失、零重复、零分片序号竞态与账目守恒。
- **并发提交与重放保护**：`handle_submit_job` 通过 `self._submit_lock` 与 SQLite `UNIQUE(tenant_id, idempotency_key)` / `PRIMARY KEY(job_id)` 双重保护消除并发无 `job_id` 同幂等键竞态；`apply_dlq_replay` 在事务内再次核验 `replayed == 0` 后更新计数、聚合与 Outbox 分片，确保重复重放绝不重复落盘。
- **下游写超时校验与缓存防旧值回填**：`ObjectStoreClient.put_object` 在遇到 `504` 或超时不确定回执时，通过 `_verify_content_sha256` 流式拉取远端对象并比对完整 SHA-256 哈希（而非仅比长度）；`handle_get_job` 与 `handle_get_summary` 使用租户隔离且携带单调 `state_version` 的版本化缓存键（`job:{tenant_id}:{job_id}:v{ver}` / `summary:{tenant_id}:{job_id}:v{ver}`），杜绝并发读穿透旧值覆盖新状态与跨租户缓存泄露，并配合 `CacheClient` 短超时（`0.35s`）与冷却探测（`1.0s`）实现快速降级与自动自愈。

## 4. 五条可核验核心工程声明（C1–C5）

- **C1（流式协议解析与边界防御）**：在 `streamforge/parser.py` 的 `_iter_binary_stream`、`iter_binary_frames`、`iter_text_records` 与 `iter_source_records` 中实现了 `SFB1`/`SFB2` 跨版本混合流式拆帧与目录字典序展开；`_find_next_magic` 支持任意 `chunk_size` 跨边界重组及流尾短魔数前缀（`S`/`SF`/`SFB`）损坏计数；`_safe_gzip_decompress` 实施 2,097,152 字节有界流式解压防御压缩炸弹；`_decode_text_line` 按 UTF-8 → GB18030 → UTF-8(replace) 逐行兜底解码并统计 `encoding_fallbacks`。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：在 `streamforge/storage.py` 中使用 SQLite WAL（`hub.db`、`PRAGMA cache_size=-8000`）与 `WITHOUT ROWID` 主键表 `seen_events(job_id, event_id)` 实现有界内存跨分片去重；`commit_batch` 在单事务内原子提交去重、聚合、DLQ、逐文件 `byte_offset`/`next_line_no` 检查点、确定性 `next_part_seq` 与 `pending_shards` Outbox；`server.py` 的 `on_startup` 启动自动接管未完成作业，`pipeline.py` 的 `flush_outbox` + `iter_binary_frames_from_offset`/`iter_text_records_from_offset` 实现 `seek` 增量续跑；`handle_submit_job` 通过 `self._submit_lock` + SQLite 唯一约束防并发幂等竞态，`apply_dlq_replay` 在事务内检查 `replayed == 0` 保证幂等重放。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：`streamforge/pipeline.py` 与 `streamforge/server.py` 将解析、清洗与 SQLite 事务提交全部通过 `asyncio.to_thread` 卸载出事件循环；`handle_submit_job` 在本地排队满或 `BrokerClient.publish(..., propagate_429=True)` 收到 Broker 429 时立即返回 HTTP `429` + 正整数 `Retry-After`；`ObjectStoreClient.put_object` 实施指数退避重试与幂等键保护，并在 504/超时时经 `_verify_content_sha256` 校验完整内容 SHA-256；`CacheClient` 实施 0.35s 短超时与 1.0s 熔断冷却探测，配合租户+版本号缓存键（`job:{tenant}:{id}:v{ver}`）实现降级（`degraded_cache: true`）、自愈与防旧值回填。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：`streamforge/server.py` 通过 `extract_tenant_id` 校验 `X-Tenant-ID`（及请求体 `tenant_id` 一致性），并通过 `_authorize_job` 在所有单作业读写/汇总/DLQ/重放/恢复接口前置校验租户归属（跨租户返回 `403`）；`StreamForgeApp` 使用 `asyncio.PriorityQueue`（`high=0 < normal=1 < low=2` + 单调序号）实现优先级调度与单作业异常隔离；`StateStore._migrate_if_needed` 在单事务内将 Stage 1 老库无损迁移至 `schema_version=2`（历史作业自动归属 `default`，唯一约束升级为 `UNIQUE(tenant_id, idempotency_key)`），保留全部历史聚合、去重与死信并自动接管在途作业。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：`cli/sfctl.ts` 零依赖实现 `status`、`dlq replay`、`verify`、`diagnose` 四个子命令及 `--tenant`（透传 `X-Tenant-ID`）；`streamObjectLines` 基于 Fetch Web `ReadableStream` 逐行流式消费对象存储分片，支持默认全量、按全局上限提前截断取消流的 `--sample N` 以及重新计算聚合比对（容差 `1e-3`）的 `--full` 核验；`cmdDiagnose` 分页流式拉取 DLQ 并直接流式写出 `header`/`device_summary`/`dlq_record`/`anomaly`/`footer` NDJSON；全命令严格落实 `0/2/3/4/5` 退出码规范。

## 5. 已知权衡与局限性

- **单机 SQLite 写串行化**：为保证 ACID 事务与零外部依赖，去重与检查点提交共用单个 `hub.db` 写事务，在极高文件并发度下批量写事务会串行排队（通过 1000 条/批的批提交降低事务频次缓解）。
- **分片级重放与缓存清理**：版本化缓存键避免了对旧版本缓存键的显式 `DELETE` 网络开销，旧键依赖 60 秒 TTL 自然过期，会在状态高频变更期间短暂占用少量 Cache 键空间。
- **CLI `verify` 内存占用**：`cli/sfctl.ts` 的 `verify` 与 `diagnose` 在流式逐行扫描落盘对象时使用内存 `Set<string>` 校验落盘 `event_id` 唯一性，在超大规模全量核验（数百万唯一 ID）下 CLI 侧内存随唯一 ID 数量线性增长（可通过 `--sample N` 控制抽样开销）。
