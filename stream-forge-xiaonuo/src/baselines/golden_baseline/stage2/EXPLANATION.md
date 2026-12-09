# 架构设计与工程实现说明（黄金校准基线 · `xiaonuo-v5.0`）

## 1. 整体架构与两阶段演进设计

系统划分为清晰的五层 Python 异步服务端（`streamforge/parser.py`、`storage.py`、`clients.py`、`pipeline.py`、`server.py`）与强类型 Node 24 原生 TypeScript 运维诊断 CLI（`cli/sfctl.ts`）。Stage 1 即落地 SQLite WAL 读写双连接检查点、16 字节 BLAKE2b 紧致去重表、每文件独立确定性分片命名、内容哈希 504 校验客户端、单调版本号缓存键与非阻塞线程卸载；Stage 2 零推倒增量扩展 `SFB2` 跨版本解析、SQLite 原地无损迁表（`ALTER TABLE` 增量补列）、租户隔离路由/缓存键与 `asyncio.PriorityQueue` 优先级抢占调度。

## 2. 流式摄取、内存控制与异步并发设计

- `parser.py` 采用游标压缩式有界 `bytearray` 滑动窗口与 `_find_next_magic` 支持 `SFB1`/`SFB2` 混排拆帧、`_safe_gzip_decompress` 2MB 单帧流式解压护栏、字符串感知的 `_exceeds_json_depth` 64 层深嵌套 JSON 预检、流尾 1–3 字节短魔数前缀损坏帧计数，以及 `_iter_bounded_lines` 128KB 单行截断流式读取器（防 2MB 无换行垃圾行撑爆内存）。
- `storage.py` 采用写连接与 `query_only=ON` 只读连接分离（`cache_size=-400/-200`, `mmap_size=0`, `temp_store=FILE`, `wal_autocheckpoint=400`），配合 16 字节 BLAKE2b `WITHOUT ROWID` 去重表与自适应有界批处理，在 20 万高基数唯一事件下将 Hub 进程工作集增量严格压在 8MB 以内。
- `pipeline.py` 与 `server.py` 将所有文件解析、清洗与 SQLite 事务卸载至 `asyncio.to_thread`，读接口走独立只读连接与内存版本索引，保障 20 路恶意洪泛下 VIP 租户 P99 读延迟稳定在 25ms 以内。

## 3. 故障恢复、并发一致与多组件容错降级

- 多文件源并发执行时采用每文件独立确定性分片命名 `s{shard_idx:03d}-p{part_seq:05d}.ndjson`（同时兼容清理 Stage 1 遗留 `part-` 孤儿对象），并在每批写前通过 `clients.put_object` 计算载荷 SHA-256，遇到 `504` 写超时未知回执时通过 `HEAD` 比对 `ETag` 是否与内容哈希吻合，对 `summary.json` 覆盖写同样附带内容摘要幂等键，彻底杜绝连环强杀分片序号竞态与覆盖写 504 静默跳过。
- `server.py` 为 `(tenant_id, idempotency_key)` 提供进程内并发锁并结合 `storage.create_job_idempotent` 捕获 SQLite 唯一键冲突原子回读，消除多路并发无 `job_id` 同幂等键建单竞态；`replay_dlq` 通过作业级 `asyncio.Lock` 串行化并发重放，在完成对象存储落盘与数据库事务提交后再递增 `state_version` 并返回 200。
- `server.py` 采用版本化缓存键（`job:{tenant}:{id}:v{ver}` / `summary:{tenant}:{id}:v{ver}`）并由只读版本缓存快速短路不存在 ID，杜绝高频翻转期非版本化 cache-aside 旧值回填与随机 ID 缓存穿透；Cache 故障采取 0.4s 短超时快速回源并自动自愈。

## 4. 五条可核验核心工程声明（C1–C5）

- **C1（流式协议解析与恶意畸形载荷防御）**：`streamforge/parser.py` 的 `iter_binary_frames` 使用游标压缩有界缓冲与 `_find_next_magic` 解析 `SFB1`/`SFB2`，通过 `_safe_gzip_decompress` 强制 2 MB 上限、`_exceeds_json_depth` 拦截深度超过 64 层的 JSON 帧并准确统计流尾 1–3 字节短魔数前缀；`iter_text_records` 通过 `_iter_bounded_lines` 对超 128 KB 无换行文本行截断隔离，按 UTF-8 → GB18030 → UTF-8 replace 逐行兜底。
- **C2（连环强杀续传、20 万高基数有界去重与并发重放一致）**：`streamforge/storage.py` 使用 16 字节 BLAKE2b `WITHOUT ROWID` `dedup_events` 表与 `commit_batch_checkpoint` 持久化每文件 `shard_idx` / `committed_part_seq` 与偏移；`streamforge/pipeline.py` 以 `s{shard_idx:03d}-p{part_seq:05d}.ndjson` 消除多文件并发强杀分片序号竞态，`replay_dlq` 使用 `self._replay_locks[job_id]` 先落盘并提交事务、更新 `state_version` 后才返回。
- **C3（非阻塞读写分离、内容哈希 504 自愈与版本化缓存）**：`streamforge/storage.py` 维护独立 `query_only=ON` 只读连接与 `state_version` 内存索引，`server.py` 使用 `_parse_json_body` 预检深嵌套 JSON、按 `(tenant_id, idem_key)` 加锁配合 `create_job_idempotent` 防并发建单竞态，并使用 `v{state_version}` 版本化缓存键防高频翻转脏读；`clients.py` 的 `put_object` 在 `504` 时经 `HEAD` 核验内容 SHA-256 `ETag` 后再决定重试，摘要覆盖写携带内容哈希幂等键。
- **C4（Stage 2 多租户隔离、优先级抢占与老库在线无损迁移）**：`streamforge/storage.py` 的 `_init_and_migrate_schema` 自动检测 Stage 1 老库并原地补齐 `tenant_id`、`state_version`、`shard_idx`、`committed_part_seq` 及联合索引且兼容旧版 `event_id` 去重表；`server.py` 强制校验租户归属（越权 `403`）；`pipeline.py` 采用 `asyncio.PriorityQueue` 实现 `high > normal > low` 抢占调度。
- **C5（Node 24 TS CLI 并发零切片流式核验、诊断与多租户运维）**：`cli/sfctl.ts` 基于原生 `node:http`/`node:https` 实现 `streamScanCleanObjects`（全量 6 路并发流式扫描、`--sample` 顺序流式达额立即 `req.destroy()` 断流），采用 `hash53Slice` 原地哈希避免 V8 `SlicedString` 固定响应大块内存，支持默认删行与 `--full` 聚合/重复篡改核验、`diagnose` 流式 NDJSON 实时首行输出及 `--tenant` 严格退出码 `0/2/3/4/5`。

## 5. 已知权衡与局限性

SQLite WAL 单文件读写分离模型面向单节点高并发异步中枢设计，若未来横向扩展至多活无状态 Hub 节点需将状态表与幂等锁迁移至分布式关系库与协调服务。
