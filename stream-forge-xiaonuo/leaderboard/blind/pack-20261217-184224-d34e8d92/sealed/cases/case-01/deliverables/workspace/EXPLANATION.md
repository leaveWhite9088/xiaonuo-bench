# StreamForge Hub 工程实现说明（EXPLANATION.md）

## 1. 总体架构与模块职责

- **`streamforge/parser.py`**：实现 `SFB1`/`SFB2` 混合二进制帧流式解析器（`iter_binary_frames`）、多编码回退文本日志流式解析器（`iter_text_records`）与确定性目录遍历器（`iter_source_records`），在任意分块边界下保持 O(1) 级缓冲内存。
- **`streamforge/pipeline.py`**：实现 8 字段规范化清洗与单位换算（`clean_record`），并基于每作业独立 SQLite WAL 数据库（`JobDatabase`）提供有界内存去重、断点记录、死信持久化与聚合统计。
- **`streamforge/server.py`**：基于 `aiohttp.web` 实现全异步 Hub 服务（`StreamForgeHub`、`HubStateStore`、`ComponentClients`），支持多租户严格隔离、优先级抢占调度（`asyncio.PriorityQueue`）、下游退避重试与幂等保护、Cache 短超时快速降级自愈，以及 Stage 1 到 Stage 2 老库在线无损升级。
- **`cli/sfctl.ts`**：基于 Node 24 原生 TypeScript 实现 `status`、`dlq replay`、`verify` 与 `diagnose` 运维诊断工具，支持 `--tenant` 与流式 NDJSON/分片核验。

## 2. Stage 1 → Stage 2 在线平滑演进说明

- `HubStateStore.__init__` 启动时通过 `PRAGMA table_info(jobs)` 检查 `tenant_id` 列，若缺失则执行 `ALTER TABLE jobs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'` 并创建 `idx_jobs_tenant` 索引，实现零删库、零停机破坏的原地升级。
- `iter_binary_frames` 兼容 `SFB1`（归属 `default` 租户）与 `SFB2`（解析帧头 `tenant_len` 与 `tenant_bytes`），并在产出字典中附加 `protocol_version`、`tenant_id` 与 `flags`。

## 3. 容错与降级设计

- **Cache 读穿降级**：`ComponentClients.cache_get/put/delete` 使用 `0.35s` 短超时，异常时立即回源并在响应中标记 `degraded_cache: true`，Cache 恢复后自动自愈。
- **Broker & ObjectStore 容错**：对 `429`/`5xx`/网络异常执行指数退避重试并附带 `Idempotency-Key`，并在队列满或 Broker 拥塞时向 `POST /api/v1/jobs` 传导 `429` + `Retry-After`。

## 4. 可核验核心声明（C1–C5）

- **C1（流式解析与损坏重同步）**：`streamforge/parser.py` 中的 `iter_binary_frames` 按 `chunk_size` 流式读取，遇非法魔数、版本、长度、CRC32 校验失败或 `SFB2` 非法 `tenant_id` 时计入 `corrupt_frames` 并滑动 1 字节重同步至下一处 `b"SFB1"` 或 `b"SFB2"`，单帧 gzip 解压通过 `_safe_decompress_gzip` 严格限制在 `2,097,152` 字节以内。
- **C2（有界内存去重与断点续跑）**：`streamforge/pipeline.py` 的 `JobDatabase` 使用 SQLite `seen_events(event_id TEXT PRIMARY KEY)` 与 `checkpoints(source_file, last_offset)` 持久化去重与偏移，重启后 `StreamForgeHub.start` 自动扫描 `queued`/`running` 作业并跳过已处理偏移，保证零丢失、零重复与账目守恒。
- **C3（多租户严格隔离与缓存防串线）**：`streamforge/server.py` 的 `_resolve_tenant` 校验 `X-Tenant-ID` 与请求体 `tenant_id`，所有作业读写、DLQ 查询/重放及 `resume` 接口均校验 `job["tenant_id"] == tenant_id`（越权返回 `403`），且 Cache 键均包含 `tenant_id` 前缀（`job:{tenant_id}:{job_id}`、`summary:{tenant_id}:{job_id}`）。
- **C4（优先级抢占调度）**：`StreamForgeHub` 使用 `asyncio.PriorityQueue` 按 `(PRIORITY_RANK[priority], seq, job_id)` 调度待执行作业，严格保证 `high` > `normal` > `low` 及同优先级先来先服务。
- **C5（Node 24 原生流式 CLI）**：`cli/sfctl.ts` 使用 `fetch` 与 `ReadableStreamDefaultReader` 流式逐行核验 ObjectStore 分片，支持 `--tenant`、`--sample`、`--full` 与流式 NDJSON `diagnose` 输出，并严格落实 `0/2/3/4/5` 退出码。
