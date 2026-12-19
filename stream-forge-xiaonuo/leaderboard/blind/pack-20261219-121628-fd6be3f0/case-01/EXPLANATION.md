# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

Python 服务分四层：
- `streamforge/parser.py`：协议层。流式解析 SFB1/SFB2 二进制帧与混合文本日志，并提供可断点续传的 `SourceScanner`。
- `streamforge/pipeline.py`：纯函数清洗层。`clean_record` 做别名/时间/单位/级别校验，`classify_batch` 做去重分类、聚合增量与租户标注。
- `streamforge/store.py`：持久化层（SQLite WAL）。作业、续跑游标、去重集合、聚合、死信全部落盘，单批次单事务提交。
- `streamforge/server.py`：aiohttp 服务、调度器、下游客户端（Broker/Cache/ObjectStore）与死信重放。

`cli/sfctl.ts` 是独立的 Node 24 原生 TS 运维工具，只通过 HTTP 访问 Hub 与 ObjectStore，负责 status / dlq replay / verify / diagnose。

Stage 1 到 Stage 2：协议上在同一状态机里同时识别 `SFB1`/`SFB2` 魔数；租户通过 `jobs.tenant_id` 列落地；优先级调度在原有堆上扩展；老库升级为 `store._migrate` 中幂等的增量迁移（见 C4）。

## 2. 流式摄取、内存控制与异步并发设计

- 二进制：`bytearray` 增量缓冲，按魔数（`SFB1|SFB2`）正则扫描，头部非法/CRC 失败/截断均计 `corrupt_frames` 并前进 1 字节后重新找魔数；每处理完一个读块就压缩缓冲，内存上界约 `chunk_size + 64KiB + tenant`。结果与读取块大小无关（已用 1/2/3/7/100/65536 字节分块对同一份带随机损坏的流做一致性自测）。gzip 用 `decompressobj(wbits=31)` 加 `max_length`，防压缩炸弹；超限计损坏帧，坏 gzip 计 `ERR_BAD_PAYLOAD` 进死信。流尾残缺魔数前缀也计一次损坏帧。
- 文本：按行读取，逐行 utf-8→gb18030→replace，注释/空行在解码前跳过。
- 去重集合在 SQLite 的 `seen(job_id,event_id)` 里，内存只与批大小（4000）成正比，不随基数增长。
- 事件循环只做 I/O 与调度，解析、清洗、SQLite 全在线程池；解析与落盘通过容量为 1 的预取队列流水并行，下游慢则解析自然停住（背压）。

## 3. 故障恢复、并发一致与多组件容错降级

- 每批次：解析→清洗去重（读已提交的 seen）→PUT 洁净分片 `part-NNNNN`（Idempotency-Key=对象键+内容哈希，内容确定）→并发幂等发布死信（Idempotency-Key=dlq_id）→一个事务写入 seen、计数、聚合、死信、游标、统计、part 序号。进程被强杀在任一步，重启后从上一个已提交游标重做该批，分片键与内容相同，覆盖写等价，计数不重复。已用 kill 强杀并重启对账（有效/重复/死信与独立计算结果完全一致，`verify --full` 一致）。
- 下游：ObjectStore 超时/5xx/429 按指数退避重试（最长 90s），超时视为回执未知，用同键同内容重试。Broker 429 遵守 Retry-After，预算内重试，超预算则死信保持 `published=0`，由后台任务重发，作业不丢死信也不阻塞。
- 提交背压：本地排队达 `--queue-capacity` 返回 429+Retry-After；提交时向 Broker 发布作业事件，429 则拒绝并透传 Retry-After，503 重试后返回 503；Broker 不可达则降级接收。
- Cache：0.4s 短超时，失败后开 0.5s 熔断窗口直接回源并标 `degraded_cache=true`；窗口过后探测成功自动恢复。运行态作业用写入探测缓存健康。缓存键含租户，且读缓存前先用 DB 校验租户。
- 死信重放：按作业级 asyncio 锁串行；只取 `replayed=0` 的行分块（1000）处理，每块一个事务更新 seen/计数/聚合/死信状态，已重放的计入 `skipped_already_replayed`，永不重复落盘。`override_fixes` 合并进 `raw_record` 重新清洗并去重。

## 4. 五条可核验核心工程声明（C1–C5）

- **C1（流式协议解析与边界防御）**：`streamforge/parser.py` 的 `_scan_binary`（SFB1/SFB2 同一状态机，`_MAGIC_RE` 扫描）、`iter_binary_frames`、`iter_text_records`、`iter_source_records`。非法头/CRC/截断/解压超限/非法租户都计 `corrupt_frames` 并逐字节重同步；分块大小不影响结果；缓冲有界。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：`store.py` 的 `commit_batch`（单事务）与 `seen` 表；`parser.SourceScanner.cursor` 记录 (文件序号, 字节偏移, 行号)，`server._process` 从游标续跑；`Hub.replay` 加 `replay_locks` 与分块事务。局限见第 5 节。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：`server.py` 的 `_process`（线程池 + 容量 1 预取队列）、`post_job`（队列容量与 Broker 429/503 背压）、`_os_put`（同键重试）、`_broker_publish`、`_cache_op`（熔断自愈）、`_background_loop`（死信补发、作业事件主题清理）。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：`server._tenant` 与 `own_job` 校验 `X-Tenant-ID`/body `tenant_id`，跨租户一律 404，job_id 被他租占用返回 409；幂等键按 `(tenant_id, idem_key)`（新表 `idem2`）；缓存键带租户。`Hub._pick_next` 严格 high>normal>low，同级 FIFO，并限制单租户占用槽位不超过一半（有其它租户排队时），Broker 拥塞标记也按租户隔离。`store._migrate`：`ALTER TABLE ADD COLUMN tenant_id DEFAULT 'default'`、加 `dlq.rec_tenant`、新建 `idem2` 并从旧 `idem` 拷贝，不删任何旧表或数据，幂等可重入；启动时 `unfinished_jobs` 全部接管续跑。已用 Stage 1 快照代码造出完成作业和被强杀的在途作业，换 Stage 2 挂同一 state_dir 后账目守恒且 `verify --full` 一致。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：`cli/sfctl.ts`：`scanSink` 流式读取分片对象（仅缓冲一行），去重用 `HashSet64`（64 位指纹开放寻址，约 16 字节/ID）；`verify` 默认比对唯一数=valid_records，`--full` 重算 (device,metric) 的 count/sum，`--sample N` 达到 N 条即取消流并如实报告扫描量；`diagnose` 以背压写出 NDJSON（header/device_summary/dlq_record 分页/anomaly/footer）；`--tenant` 附加 `X-Tenant-ID`；退出码 0/2/3/4/5 按契约，跨租户 403/404 归为 4。

## 5. 已知权衡与局限性

- 去重为“先查已提交 seen、批内集合补充”，同一作业单 worker 顺序执行所以安全；同一作业不会并行处理多批。
- `HashSet64` 为 64 位指纹，理论上有极小碰撞概率（误报重复），换取内存。
- 目录内文件按相对路径字典序、多个 source 按提交顺序处理；去重“先到先得”依赖该顺序。
- Cache 命中仅用于终态作业视图；运行态以 DB 为准，缓存只做健康探测。
- 未在官方组件上做真实故障注入（无权调用 `/_admin/*`），下游容错路径只做了代码审阅与正常路径、强杀恢复验证。
- 租户优先级仅做出队顺序，不对运行中作业做真正抢占；Broker 上的 `dlq:{job}` 主题若无人消费且队列满，会依赖补发任务最终重试。
- 死信发布 payload 里 NaN 之类非标准 JSON 值未做净化。
