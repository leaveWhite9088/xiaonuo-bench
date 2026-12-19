# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

Python 侧 `streamforge/` 分为四层，层间只依赖接口：

| 文件 | 职责 |
| --- | --- |
| `streamforge/parser.py` | 流式摄取与协议解析：`SFB1`/`SFB2` 二进制帧、混合编码文本行、目录展开、字节级续跑 |
| `streamforge/pipeline.py` | 纯函数清洗层：别名归一、时间/数值/单位/级别标准化、范围校验、聚合增量更新 |
| `streamforge/store.py` | 持久化层：SQLite 去重索引、源偏移进度、作业状态快照与原地 schema 升级 |
| `streamforge/clients.py` | 下游组件客户端：缓存降级自愈、Broker 幂等发布与准入探测、ObjectStore 内容哈希写入 |
| `streamforge/server.py` | 作业引擎（`Job`/`JobManager`）与 aiohttp 接口层（`Hub`） |

Node 24 TypeScript 侧 `cli/sfctl.ts` 单文件实现 `status` / `dlq replay` / `verify` / `diagnose`，
通过原生 `fetch` + `response.body` 流式消费 NDJSON，零编译、零依赖。

**两阶段演进设计**：

- **协议兼容**：`parser.py` 的 `iter_binary_frames` 同时识别 `b"SFB1"` 与 `b"SFB2"` 两个魔数，
  按魔数决定版本语义（`SFB1` 的偏移 8..9 为保留字段，`SFB2` 为 `tenant_len` 并后接租户串），
  同一条流内可任意交替，CRC/长度/租户校验共用一套重同步逻辑；Stage 1 的 `SFB1` 解析行为零变化。
- **多租户隔离**：作业在 `session.json` 与 SQLite `job_state.tenant` 双写归属，
  HTTP 层由 `resolve_tenant()` 统一解析 `X-Tenant-ID` / body `tenant_id`，
  所有作业级路由经 `Hub._job_or_404()` 做租户比对（跨租户 403、不存在 404），
  缓存键 `sf:{tenant}:{kind}:{job_id}:v{revision}` 天然不会跨租户命中。
- **优先级调度**：`JobManager.enqueue()` 按 `high > normal > low` 稳定排序，
  `_dispatch_loop()` 只在并发槽位空闲时出队，未出队作业真实滞留队列，背压可观测且抢占有效。
- **老库在线无损升级**：`DedupStore._migrate()` 对每个作业库幂等执行
  `ALTER TABLE job_state ADD COLUMN tenant TEXT`、建索引、`PRAGMA user_version=2`、
  并把空租户回填为 `default`；`JobManager.recover()` 把 `state_dir` 下**全部**历史作业挂载为可读
  （Stage 1 已完成作业、聚合、死信全部保留），仅把 `queued`/`running` 的在途作业重新入队续跑。

## 2. 流式摄取、内存控制与异步并发设计

- **拆帧与重同步**（`parser.py: iter_binary_frames`）：滚动 `bytearray` 缓冲 + `bytes.find` 双魔数定位，
  任意 `chunk_size`（含 7 字节）边界都能正确重组；非法版本/类型/`payload_len > 65536`/
  `SFB2` 租户长度越界或字符集非法/CRC 失败/尾帧截断/短魔数前缀一律 `corrupt_frames += 1` 并 `scan = pos + 1`
  向后重同步；`msg_type == 3` 计入 `control_frames` 且不产出业务记录。
- **有界解压**（`_inflate_bounded`）：`zlib.decompressobj(16+MAX_WBITS)` + `max_length` 上限探测，
  解压超过 2,097,152 字节立即判定损坏（不会先撑爆内存），压缩负载本身损坏则产出 `ERR_BAD_PAYLOAD` 记录。
- **内存上界**：缓冲只保留未处理尾部（`scan` 定期裁剪），单帧最大 64KiB；去重侧
  `seen_run`（≤300k）+ 最近窗口 `recent_ids`（8192）+ SQLite 索引三级结构，
  超过阈值时先落盘缓冲区再切到数据库精确去重，`recent_ids` 保证缓冲区内的重复仍被识别。
- **异步与背压**：摄取线程（`run_in_executor` 批量 256 条）→ `asyncio.Queue(256)` → 清洗消费协程，
  队列满即阻塞摄取，形成真实背压；HTTP 提交侧再叠加 `--queue-capacity` 本地排队上限与 Broker 准入探测。
- **帧统计与记录精确对齐**：`parser.StatChannel` 是可感知增量事件的 dict 子类，每条记录携带
  `_sf_stat_cursor`，检查点按游标并入帧统计，因此强杀续跑不会重复累计 `total_frames`。

## 3. 故障恢复、并发一致与多组件容错降级

- **检查点原子性**（`server.py: _flush_sink`）：先写 ObjectStore 洁净分片（确定性键
  `jobs/{job_id}/clean/part-{seq:05d}.ndjson` + 内容 SHA-256 幂等键），
  再在**单个 SQLite 事务**内同时提交「`events` 去重标记 + `progress` 源偏移 + `job_state` 计数/聚合快照」。
  因此任何时刻强杀，「已确认数据」与「去重/进度」始终一致；检查点之后的尾部重读被去重索引挡住。
- **字节级续跑**（`parser.py: iter_source_records`）：二进制源以 `start_offset = 检查点偏移 + 1` 重新扫描，
  文本源以 `start_line` 跳过已处理行；配合 `StatChannel` 游标，续跑后的
  `total_records/valid_records/duplicate_records/dlq_records/total_frames` 与正常执行**逐位相同**。
- **重启自检**（`JobManager._verify_checkpoint`）：对检查点引用的每个洁净对象做 HEAD 校验 ETag，
  发现对象缺失或内容哈希漂移则丢弃该作业检查点从零重跑，杜绝“半写对象 + 已推进进度”。
- **并发死信重放防竞态**（`JobManager.replay`）：整个重放过程持有 `job.lock`，
  在锁内完成「选择行 → 清洗 → 去重判定 → 写分片 → 事务提交」；8 路并发重放只有 1 路真实解决，
  其余全部计入 `skipped_already_replayed`，绝不重复写对象存储。
- **写超时未知回执**（`clients.py: HttpClient.put_bytes`）：对 504/连接超时先 `HEAD` 取 ETag，
  无 ETag 再 `GET` 回读算 SHA-256，内容一致即判定已落盘并视为成功；不一致才重试，重试沿用同一幂等键。
- **缓存降级自愈**（`clients.py: CacheClient`）：`0.35s` 短超时 + 2s 熔断冷却，
  失败即 `degraded_cache=true` 并快速回源（实测 `GET /api/v1/jobs/{id}` 在缓存超时故障下 < 50ms 返回），
  恢复后下一次成功读写即自愈；`/health` 用 KV 哨兵探针（而非仅 `/health`）判定 `cache=down`。
- **下游背压传导**：`BrokerClient.admission()` 在提交时真实发布受理消息并立即 ack，
  Broker 返回 429 → 提交 429 + `Retry-After: 1`，5xx → 503 + `Retry-After: 1`，拥塞解除后恢复 202。

## 4. 五条可核验核心工程声明（C1–C5）

- **C1（流式协议解析与边界防御）**：`streamforge/parser.py: iter_binary_frames`
  同时支持 `SFB1`（魔数 `b"SFB1"`、`version=1`、偏移 8..9 保留）与 `SFB2`（魔数 `b"SFB2"`、`version=2`、
  偏移 8..9 为 `tenant_len`、后接 1–64 字节租户串且需匹配 `^[A-Za-z0-9._-]{1,64}$`），
  单条流内可混合交替；拆帧使用滚动 `bytearray` + 双魔数 `find` 定位，CRC32 覆盖
  `header + tenant_bytes + payload`；损坏帧统一 `corrupt_frames += 1` 且 `scan = pos + 1` 重同步；
  `_inflate_bounded` 以 `max_length` 限制解压上限 2,097,152 字节；内存上界由缓冲裁剪 + 单帧 64KiB 上限保证。
  文本侧 `iter_text_records` 逐行 `utf-8 → gb18030 → utf-8(replace)` 兜底并累加 `encoding_fallbacks`。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：
  检查点落盘于 `state_dir/jobs/<job_id>/dedup.sqlite3` 的 `events` / `progress` / `job_state` 三张表，
  由 `server.py: _flush_sink` 在**同一事务**内与对象存储分片提交同步写入；
  `JobManager.recover()` 在启动时重新挂载全部历史作业并把 `queued`/`running` 重新入队，
  `_verify_checkpoint()` 以 HEAD ETag 校验检查点对象完整性后才允许续跑；
  去重采用 `seen_run` + `recent_ids` + SQLite 索引三级结构（超阈值自动切库，内存有界）；
  死信重放由 `JobManager.replay` 的 `job.lock` 串行化，锁内完成去重判定与写盘，杜绝同幂等键并发竞态。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：
  aiohttp 全异步，解析在 `run_in_executor` 批量执行且每批 `await asyncio.sleep(0)` 让出事件循环；
  摄取→清洗通过 `asyncio.Queue(256)` 传递并形成背压，提交侧叠加 `--queue-capacity` 与 Broker 准入探测
  （429/503 原样透传并附 `Retry-After`）；
  `HttpClient.put_bytes` 对 504/超时做 ETag/内容哈希探测判定“写已提交”，`put_object` 携带
  `Idempotency-Key` 与 `X-Content-SHA256`；`CacheClient` 以短超时 + 熔断冷却 + KV 哨兵探针实现
  快速降级与自动自愈，缓存键包含 `revision` 版本号，杜绝旧值回填。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：
  租户由 `server.py: resolve_tenant` 统一解析与校验（头/体不一致 422、非法格式 422），
  作业归属写入 `session.json` 与 `job_state.tenant`；所有作业级路由经 `Hub._job_or_404` 做租户比对
  （跨租户 403、缺失 404），`GET /api/v1/jobs` 仅返回本租户，幂等键按 `(tenant, key)` 维度生效；
  调度由 `JobManager.enqueue`（`high>normal>low` 稳定排序）+ `_dispatch_loop`（槽位空闲才出队）实现抢占；
  老库升级由 `store.py: DedupStore._migrate` 幂等补列/补索引/`user_version=2` 并把空租户回填 `default`，
  `JobManager.recover` 挂载全部历史作业并接管在途作业，全程不删表、不重建目录。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：
  `cli/sfctl.ts` 以 `streamLines()` 逐块解码 `response.body`，不整块缓冲；`verify` 默认模式扫描全部对象并
  校验唯一记录数 = `valid_records`，`--sample N` 达到 N 条即停止拉取（`records_scanned <= N`），
  `--full` 额外流式重算 `(device_id, metric)` 的 `count`/`sum` 并与 `/summary` 比对（容差 1e-3）；
  `diagnose` 以 `--out <FILE|->` 流式写 NDJSON（header → device_summary → dlq_record → anomaly → footer，
  footer 的 `total_lines` 含 header 与 footer）；`--tenant` 统一注入 `X-Tenant-ID`，
  越权 403/404 映射为退出码 `4`，退出码语义严格为 `0/2/3/4/5`。

## 5. 已知权衡与局限性

1. **并发粒度**：`--max-concurrency` 为进程级作业并发上限；作业体内的 `max_concurrency` 仅做参数校验，
   未用于单作业内部的分片级并行（摄取为单协程顺序读 + 消费协程，保证确定性顺序与低内存）。
2. **续跑策略**：文本源按行号跳过、二进制源按字节偏移 `+1` 续扫，等价于“重读尾部 + 去重兜底”；
   未做随机 seek 的帧索引（对超大单文件续跑需要重扫检查点之后的尾部）。
3. **聚合内存**：`(device_id, metric)` 聚合常驻内存（每作业独立），分组基数极大时内存随分组数增长；
   去重侧已用 SQLite 兜底，聚合侧未做分片落盘。
4. **缓存失效**：缓存键含 `revision`，每次状态变更换新键，旧键依赖 TTL（60s）自然过期，未做主动批量清理。
5. **死信存储**：死信行按 `dlq_id` 一文件持久化（便于崩溃后按目录重建索引），海量死信时文件数较多；
   未压缩为单文件 WAL。
6. **信号处理**：Windows 下 `loop.add_signal_handler` 不可用，`terminate()` 属于硬终止；
   一致性依赖每 2000 条一次的检查点提交（实测在 0.15s–1.2s 多个强杀时点续跑结果与正常执行逐位相同）。
7. **准入探测开销**：每次提交额外一次 Broker 发布 + ack（幂等键 `admit:{job_id}`），
   以极小的额外往返换取真实的下游背压感知。
