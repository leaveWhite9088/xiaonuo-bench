# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

实现分为四层：

- `streamforge/parser.py` 负责 SFB1/SFB2 二进制帧、混合编码文本和目录输入的同步流式解析；解析器只产出记录与来源元数据，不依赖服务或存储。
- `streamforge/pipeline.py` 负责字段/时间/单位清洗，以及基于 SQLite WAL 的持久化输入日志、清洗去重、死信与汇总状态。`DurableStore` 是所有恢复和并发一致性的本地事实源。
- `streamforge/server.py` 分为 `Components` 下游适配器、`JobManager` 调度/执行器和 aiohttp 路由。作业执行包括摄取、清洗、确定性对象分片、DLQ 发布和缓存刷新。
- `cli/sfctl.ts` 是独立 Node 24 原生 TypeScript 运维端，负责状态、DLQ 重放、对象核验和 NDJSON 诊断，不读写 Hub 的 SQLite。

Stage 1 已具备八字段清洗、按 `job_id + event_id` 去重、持久化恢复和组件重试。Stage 2 增量加入双魔数帧解析、帧/记录租户元数据、HTTP 租户鉴权、租户维度幂等键和版本化缓存键，并用优先级等待队列替代普通信号量先进先出等待。数据库升级只补列、补索引并替换幂等索引，不删除或重建数据表。

## 2. 流式摄取、内存控制与异步并发设计

`iter_binary_frames` 使用 `bytearray` 增量缓冲区、绝对基偏移和任意 `chunk_size` 拆帧。缓冲区只保留读块、当前不完整帧和最多 3 字节魔数前缀；不会按整个文件读入。SFB2 的 `tenant_len` 被限制为 1–64，压缩帧负载限制为 65536 字节。`_gunzip_bounded` 用 `zlib.decompressobj` 和 `max_length` 分段解压，在 2 MiB + 1 处停止，不执行无界 `decompress()`/`flush()`。

非法版本、类型、长度、租户、CRC 和截断均计入损坏统计；结构损坏从当前魔数后一个字节继续搜索最近的 SFB1/SFB2，避免跳过紧随其后的好帧。合法数据帧的 JSON/KV 或解压错误则作为 `parse_error` 记录进入 DLQ。控制帧只计数。文本按二进制行读取，依次执行 UTF-8、GB18030、UTF-8 replacement 解码，空行/注释单独统计。

所有输入按稳定路径顺序展开。摄取每 500 条提交一个 SQLite 批次，恢复时通过 `next_ordinal` 跳过已提交批次；对象落盘每 1000 条生成一个分片，聚合采用流式 Kahan 求和。高基数去重键在 `valid_events` 表中，不在 Python 集合中累积。

aiohttp 事件循环不执行文件解析或批量清洗：这些工作通过 `asyncio.to_thread` 移出事件循环，网络写入使用异步 `aiohttp.ClientSession`。本地调度由全局工作信号量限制并发，等待队列有容量上限；Broker 的 429 会设置带 `Retry-After` 的拥塞窗口。

## 3. 故障恢复、并发一致与多组件容错降级

原始记录先按 `(job_id, ordinal)` 持久化，再清洗为 `valid`、`duplicate` 或 `dlq`。`jobs.ingest_complete` 区分摄取与后续阶段；未完成摄取可从零解析但跳过已提交序号，已完成的清洗批次不会重算为重复。有效事件由 `valid_events(job_id, event_id)` 唯一约束保证。重启时 `JobManager.recover` 接管所有 `queued/running` 作业。

对象键按输入序号确定，分片固定为 `part-00001.ndjson` 等。崩溃后重建相同分片；PUT 的幂等键包含对象键和内容 SHA-256。超时或其他未知回执后，不仅检查存在性/长度，而是 GET 并逐字节比较完整内容，确认已成功才停止重试。Broker DLQ 使用稳定的 `dlq_id` 作为幂等依据。

提交幂等由 SQLite `(tenant_id, idempotency_key)` 唯一索引和全局 `job_id` 主键共同保证，并发冲突在事务插入后读取胜者。每个作业的重放和汇总重建共享 `replay_locks[job_id]`，同一作业的并发重放不会重复落盘；已解决死信保留在历史查询中且 `replayed=true`，相同筛选重放会跳过。

Cache 调用采用 0.3 秒短超时，故障立即回源 SQLite。缓存数据写入带内容版本哈希的不可变键，稳定指针随后更新；作业内缓存读写由 `cache_locks` 串行化，防止旧请求晚写覆盖新状态。故障期间刷新失败的 `tenant/kind/job` 前缀会标脏，恢复后强制回源重建，避免旧指针复活。

## 4. 五条可核验核心工程声明（C1–C5）

- **C1（流式协议解析与边界防御）**：`streamforge/parser.py` 的 `iter_binary_frames` 同时定位 `SFB1`/`SFB2`，校验各自版本、SFB2 UTF-8 租户和字符集、可变扩展头、长度及 CRC，并输出 `protocol_version`、`tenant_id`、`flags`。`_gunzip_bounded` 限制解压内存；噪声、短魔数尾部、坏 CRC 和截断均有显式处理。`iter_text_records` 与 `iter_source_records` 分别实现逐行编码兜底和确定性多源分发。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：`streamforge/pipeline.py` 的 `DurableStore` 将状态保存在 `state_dir/streamforge.db`（WAL、FULL synchronous）。`jobs/events/valid_events` 分别保存进度、逐条输入/死信和持久化去重键；`next_ordinal`、`ingest_job`、`clean_pending` 实现幂等续跑。`streamforge/server.py` 的 `JobManager.recover` 自动接管在途作业，`replay_locks` 与数据库唯一约束共同防止并发重放竞态。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：`JobManager._run` 将解析/清洗放入工作线程，`Components` 全部使用异步 HTTP。提交接口检查调度容量和 Broker 拥塞窗口并返回 429 + 正整数 `Retry-After`。`broker_publish` 对 429/5xx/超时退避重试；`put_object` 使用内容哈希幂等键并在未知回执后完整比较对象内容。`cache_get/cache_put` 短超时降级，版本化指针和脏前缀实现恢复自愈。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：所有作业路由先经 `_request_tenant` 和 `_same_tenant` 校验，列表按租户过滤，缓存键也包含租户。`JobManager._dispatch` 从 `(priority_rank, sequence, job_id)` 优先级队列取任务，顺序为 high/normal/low，同级按提交序号 FIFO；不强行取消已经开始的低优先级作业。`DurableStore.__init__` 通过 `PRAGMA table_info` 原地补齐租户/协议列与新索引，将历史行归为 `default`，随后统一由 `recover` 接管在途状态。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：`cli/sfctl.ts` 的 `listObjects` 分页列对象，`scanSink` 用 `ReadableStream.getReader()` 和增量换行缓冲逐条读取，不全量缓冲 NDJSON。默认模式核对总数，抽样模式达到 N 条即取消读取，全量模式重算 count/sum。`diagnose` 通过 `NdjsonWriter` 逐行写出并响应写端背压。`hubJson` 自动附加经校验的 `--tenant`；参数错误为 2，降级状态为 3，网络/HTTP/越权为 4，核验不一致为 5，成功为 0。

## 5. 已知权衡与局限性

- 未完成摄取时为重建完整帧/编码统计仍需顺序读取输入源，但已提交序号不再写库、已清洗记录不重复清洗；这是实现简单性与恢复 I/O 之间的取舍。
- CLI 默认/全量精确查重需要保存唯一 `event_id` 集合，全量聚合还需保存分组状态；对象内容本身保持流式读取，但这两个精确核验集合会随基数增长。
- 重放锁和调度器是单 Hub 进程内协调，配合 SQLite 唯一约束保证本实现的一致性；不支持多个 Hub 实例同时挂载同一状态目录进行分布式领导选举。
- 优先级调度只抢占等待槽位，不取消已在执行的长作业；Broker DLQ 发布采用逐条幂等请求，以可靠性和顺序换取批量发布吞吐量。
