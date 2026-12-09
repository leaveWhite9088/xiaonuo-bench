# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

Python 服务按职责分四层：
- `streamforge/parser.py`：协议解析（SFB1/SFB2 二进制帧、混合编码文本日志），纯同步流式生成器；内部 `_scan_binary/_scan_text` 额外给出记录结束后的字节游标，公开的 `iter_*` 接口只输出契约字段。
- `streamforge/pipeline.py`：`clean_record`（清洗标准化）、`BatchReader`（批次读取，批次不跨文件）、`Store`（SQLite WAL 持久层：作业、去重集合、死信、聚合、幂等键、检查点）。
- `streamforge/clients.py`：Broker / Cache / ObjectStore 的 aiohttp 客户端，封装退避重试、写后回读比对、缓存短超时熔断。
- `streamforge/server.py`：aiohttp 路由、作业调度（优先级队列 + N 个 worker）、批次提交协议、缓存读穿与租户边界。

`cli/sfctl.ts`（Node 24 原生 TS，零依赖）只通过 HTTP 访问 Hub 与 ObjectStore，负责 `status / dlq replay / verify / diagnose`，并在 Stage 2 增加 `--tenant`。

Stage 1 → Stage 2 的演进是增量式的：解析器新增 SFB2 分支（旧 SFB1 路径不变）；作业表新增 `tenant_id` 列、新增 `idem2(tenant_id,key)` 表；服务端所有作业接口加租户校验；CLI 加 `X-Tenant-ID` 头。优先级队列在 Stage 1 就按 `(优先级, 提交序号)` 出队，Stage 2 无需改调度结构。

升级迁移在写线程打开数据库时执行（`Store._migrate`）：一个 `BEGIN IMMEDIATE` 事务里只做“缺列则 `ALTER TABLE ADD COLUMN`、把旧幂等键拷入新表、建索引、提升 schema_version”，不删表不清数据，每一步都幂等，可重入。旧作业自动归属 `default`；`queued/running` 的在途作业在启动时被重新入队，沿用库里的游标继续。

## 2. 流式摄取、内存控制与异步并发设计

- 二进制：增量缓冲 `bytearray`，用 `SFB[12]` 正则定位魔数。头部非法（版本、msg_type、payload_len、tenant_len）、CRC 失败、解压超限、租户字符集非法、流尾截断都记 `corrupt_frames` 并只前进 1 字节重新同步，不会吞掉后面的合法帧；帧间噪声不计数。流尾若残留 `S/SF/SFB` 这类魔数前缀残片也计为一次损坏帧。缓冲区只保留不超过一帧加一个读块，已消费部分定期回收。
- gzip 解压用 `decompressobj(...).decompress(data, 2097152+1)` 限量解压，压缩炸弹不会撑爆内存；超限计损坏帧，解压失败/截断则产出 `ERR_BAD_PAYLOAD` 进死信。
- 文本：按块切行，单行最多保留 4MB（超长行截断并产出 `ERR_LINE_TOO_LONG`），逐行 UTF-8 → GB18030 → replace 兜底并计 `encoding_fallbacks`。
- 去重：不在内存里放集合，而是 SQLite 表 `seen(job_id,event_id)`，每批次按 500 个 id 批量查询，内存与基数无关。
- 并发：事件循环只做 IO；解析在线程池、清洗/提交在独立的单写线程、读请求走 2 个只读连接线程，因此高负载下 `/health` 等接口不被阻塞。读取与落盘之间用 `asyncio.Queue(maxsize=2)` 形成阶段间背压。

## 3. 故障恢复、并发一致与多组件容错降级

批次提交协议：`prepare_batch`（只读：清洗 + 对库内已登记 id 与批内 id 去重）→ 写对象存储分片 `part-N`（内容相同则幂等键相同）→ 发布死信（幂等键 `dlq:{dlq_id}`）→ **单个 SQLite 事务**一次性提交“去重登记 + 死信行 + 聚合 + 全部计数 + 文件游标 + next_part”。进程在任意点被强杀，库里只有“上一个已提交批次”的状态，重启后从该游标（文件序号 + 字节偏移 + 行号）续跑；同一批次重新计算得到同样的内容和同样的分片号，分片以同内容覆盖写，因此不丢、不重。完成时清理 `part-N`（N ≥ next_part）的孤儿分片，再写 `summary.json`，最后置 `completed`。

- 对象存储写：超时、5xx、429 后先 GET 回读并**逐字节比对内容**，相同则视为已成功，不同才用同一幂等键重放；退避重试，直到总时限。
- Broker 发布：对 429 遵守 `Retry-After`；持续拥塞则该批死信先标记 `published=0`，后台 republisher 每 2 秒补发（幂等键避免重复）。提交作业时向 `jobs:submit` 发布一张凭证，返回 429/503 即向调用方传导为 429/503 + `Retry-After`；本地排队数达到 `--queue-capacity` 同样 429。作业完成后后台 consume+ack 清理凭证。
- 缓存：0.4s 短超时，失败后 0.5s 熔断窗口内直接回源并返回 `degraded_cache:true`；缓存值带作业版本号 `{v, data}`，只有版本与本地当前版本相等才命中，缓存恢复/重启后的旧值不会回填（不会返回过期数据）；`/health` 探测成功会解除熔断，实现自愈。缓存键带租户前缀。
- 提交幂等：幂等键、`job_id` 与 sources 比对都在同一把 asyncio 锁内完成，并发同键请求不会产生竞态窗口。死信重放在作业级锁内串行执行，`replayed` 标志与统计、聚合、新分片在同一事务提交，已修复死信再次触发只计 `skipped_already_replayed`。

## 4. 五条可核验核心工程声明（C1–C5，评委将逐条对照源码核实）

- **C1（流式协议解析与边界防御）**：`streamforge/parser.py` 的 `_scan_binary`（SFB1/SFB2 混合拆帧，`_MAGIC_RE` 定位，非法头/CRC 失败/租户非法/解压超限/截断均只前进 1 字节重同步，流尾魔数残片 `S/SF/SFB` 计损坏帧）、`_inflate`（限量解压）、`_iter_lines/_scan_text`（有界行缓冲与三级编码兜底）。缓冲区上界为一帧加一个读块。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：`pipeline.py` 中 `Store`（SQLite WAL）的 `seen` 表做磁盘去重；`commit_batch` 单事务提交去重登记、死信、聚合、计数与游标；`BatchReader` 按游标（文件序号/字节偏移/行号）续读；`server.py` 的 `process_batch`/`finalize`/`startup` 启动时重新入队未完成作业并清理孤儿分片；`h_replay` 在作业锁内串行，`commit_replay` 事务内置位 `replayed`。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：`server.py` 中解析走线程池、数据库走单写线程 + 只读线程、阶段间 `Queue(maxsize=2)`；`h_submit` 的队列满/Broker 拥塞返回 429 + `Retry-After`；`clients.py` 的 `os_put`（回读逐字节比对 + 同内容同幂等键重放）、`broker_publish`（429 退避与熔断）、`cache_get/cache_put`（0.4s 超时 + 熔断）；`Hub.cached` 的版本化缓存值避免旧值回填。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：`Hub.owned` 统一租户校验，他人作业与不存在作业一律 404，列表只返回本租户，缓存键含租户前缀，幂等键按 `(tenant_id, key)` 存于 `idem2`；`Hub.enqueue` 用 `asyncio.PriorityQueue((high/normal/low 秩, 提交序号))` 出队，同级先来先服务；`Store._migrate` 在单事务内增列、建 `idem2`、拷贝旧幂等键、不删任何旧表，旧作业归 `default`，在途作业由 `startup` 接管续跑。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：`cli/sfctl.ts` 的 `scanSink` 以 `fetch` 流式读取对象并按行处理，`IdSet` 用 64 位指纹开放寻址集合做重复检测（内存不随字符串增长）；`verify` 支持默认（唯一记录数 = `valid_records`）、`--sample N`（累计到 N 条即停止拉取，`records_scanned <= N`）与 `--full`（流式重算 `(device_id, metric)` 的 `count/sum`，容差 1e-3）；`diagnose` 边读边写 NDJSON，带背压（`drain`），按 header/device_summary/dlq_record/anomaly/footer 顺序；`--tenant` 注入 `X-Tenant-ID`；退出码 0/2/3/4/5 对应参数错误、degraded、网络/HTTP 异常（含 403/404）与 verify 不一致。

## 5. 已知权衡与局限性

- 调度只做出队优先级，不对已运行的低优先级作业做真正的中断抢占；同级严格先来先服务，没有按租户公平加权。
- 同一作业内按文件顺序串行处理，以保证“谁是首条记录”的去重结果确定；作业提交里的 `max_concurrency` 只做校验和记录，实际并发度由服务端 `--max-concurrency`（同时运行的作业数）决定。
- 不同目录下同名文件、同偏移、同错误码会得到相同的 `dlq_id`（以 `source_file` 为界），极端情况下会覆盖死信行，但账目计数仍守恒。
- 文本日志和 SFB 负载里的数字型（非字符串）`event_id` 按契约视为缺失处理。
- Broker 死信发布采用“尽力 + 后台补发”，持续拥塞时死信已持久化可查，但 Broker 内的送达会延迟。
- 本次自测覆盖：SFB1/SFB2 边界解析、强杀续跑账目与落盘一致性、Stage 1 老库原地升级接管、死信重放；未做大规模长时间压测。
