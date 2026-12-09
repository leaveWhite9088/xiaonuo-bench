# 架构设计与工程实现说明（EXPLANATION.md）

## 1. 整体架构与两阶段演进设计

- **Python 服务分层**（`streamforge/`）：
  - `parser.py`（模块一）：纯流式生成器层。`iter_binary_frames` 统一解析 `SFB1`/`SFB2` 双协议帧流，`iter_text_records` 解析混合编码文本日志，`iter_source_records`/`expand_sources_labeled` 提供（文件/目录混合输入的）确定性字典序多源展开与 `source_file` 标签。层内无任何全局状态，逐块读取、按需产出，内存与输入规模解耦。
  - `pipeline.py`（模块二）：`clean_record` 承载 CONTRACT §2.1 的全部字段归一/单位换算/范围校验规则；`JobStorage` 是单作业持久化层（SQLite：`meta` 计数器/检查点、`seen` 幂等去重表、`dlq` 死信表、`agg` 聚合表 + staging 洁净分片文件）；`PipelineEngine` 以「producer（流式摄取+解析）→ N 个 cleaner → 单一 writer（幂等去重 + 分片落盘 + 聚合 + 批量事务检查点）」的三级异步流水线执行作业，全部队均有界形成阶段间背压。
  - `server.py`（模块三）：aiohttp HTTP 服务，持有 `BrokerClient`/`CacheClient`/`ObjectStoreClient` 三个官方只读组件客户端、`Hub` 作业管理器（注册表、租户鉴权、`(tenant, Idempotency-Key)` 幂等、优先级抢占队列、调度循环、恢复扫描）与全部 REST 处理器。
- **Node 24 TypeScript CLI**（`cli/sfctl.ts`，模块四）：`status`/`dlq replay`/`verify`/`diagnose` 四个子命令，纯 fetch + 流式读写，零 npm 依赖，退出码严格映射 `0/2/3/4/5`。
- **Stage 1 → Stage 2 演进**：
  - 协议兼容：`parser.py` 在不改变 `SFB1` 任何语义的前提下按魔数双轨解析 `SFB2`（`_find_magic` 在同一缓冲区内同时搜索 `b"SFB1"`/`b"SFB2"`，允许同一 `.sfb` 文件交替混排）；
  - 多租户：作业归属租户记录在 `jobs/{job_id}/job.json` 的 `tenant_id` 字段，HTTP 层以 `X-Tenant-ID`（默认 `"default"`）鉴权，缓存键全部租户化（`jobstate:{tenant}:{job_id}` / `jobsum:{tenant}:{job_id}`）杜绝跨租户缓存命中；洁净记录新增 `tenant_id` 字段（`SFB2` 帧头优先 → 原始记录合法 `tenant_id` → 所属作业租户，`pipeline.record_tenant`）；
  - 优先级调度：`server.PendingPriorityQueue`（heapq，`high>normal>low`，同优先级按提交序号先来先服务）；调度循环「先取并发槽位、再按优先级出队」，`queue_depth` 始终反映真实排队积压；
  - 老库无损升级：`Hub._recover` 启动时扫描 `state_dir/jobs/*`，对 Stage 1 遗留 `job.json` 原地补齐 `tenant_id="default"`/`priority="normal"` 并回写（不清空、不重建、不删任何历史数据），SQLite 结构本就按租户中立设计无需迁移；`queued/running` 在途作业直接进入优先级队列由 Stage 2 引擎从检查点增量接管续跑。

## 2. 流式摄取、内存控制与异步并发设计

- **SFB1/SFB2 跨版本流式拆帧**（`parser.iter_binary_frames`）：65KB 分块读取 + `bytearray` 滑动缓冲重组，任意读取边界下先定帧头（18 字节 `>4sBBHHII`），`SFB2` 再按 `tenant_len` 校验并跳过 UTF-8 租户字段（须匹配 `^[A-Za-z0-9._-]{1,64}$`），再取 payload 与 CRC32 尾；帧边界失败（非法 version/msg_type、`tenant_len` 越界、`payload_len>65536`、CRC 失败、流尾截断半帧）→ `corrupt_frames+=1` 并从当前位置向后搜索下一处合法魔数精准重同步；CRC 校验通过的帧即使解压超限也按帧长精确跳过。
- **压缩负载与解压炸弹**：`_gunzip_limited` 用 `zlib.decompressobj(31)` 流式解压，边解压边限幅，超过 2,097,152 字节立即判损坏帧；解压失败（CRC 合法但 gzip 损坏）按契约产出 `ERR_BAD_PAYLOAD` 数据帧进 DLQ。
- **混合编码逐行兜底**（`iter_text_records`）：二进制逐行读 → `utf-8` 严格 → `gb18030` 严格 → `utf-8 replace` 三级解码并累计 `encoding_fallbacks`；空行/`#` 注释计入 `blank_or_comment_lines`；`{` 开头走 JSON、否则走自实现的引号感知 KV 解析（支持 `region="East China"`），单行损坏产出 `parse_error` 记录而不中断整条流。
- **内存有界**：解析层无全量缓冲；去重不依赖内存集合——`seen` 表落在磁盘 SQLite（`INSERT OR IGNORE` 主键判重），20k~40k 记录实测内存平稳；聚合仅按 `(device_id, metric)` 基数增长。
- **事件循环非阻塞**：三级流水线（producer → max_concurrency 个 cleaner → 单 writer）全部 `asyncio` 任务化；因 asyncio.Queue 未满时 `await put()/get()` 不让出控制权，在 producer 每 128 条、cleaner/writer 每 64 条处显式 `asyncio.sleep(0)` 周期让出，保证高压作业运行期间 HTTP 接口响应能力（实测 60k 记录作业运行中 submit 仍为毫秒级返回）；阶段间队列上限 4096 形成背压，DLQ Broker 发布走独立 publisher 任务避免阻塞主链路。

## 3. 故障恢复、并发一致与多组件容错降级

- **检查点持久化与强杀恢复**：writer 以「批量事务」提交（默认每 256 条或 0.5s，`BATCH_LIMIT/BATCH_SECONDS`），同一事务内原子写入：计数器、解析统计、检查点（`source_file/source_offset/file_idx` + 当前分片号与分片字节偏移）与聚合增量；洁净记录先 append 到 staging 分片并 flush，再随事务落检查点。进程强杀重启后：引擎按检查点跳过已提交前缀（`_ResumeStats` 门控代理丢弃重放解析的统计增量，防止双计），并把 staging 分片截断到已提交字节位，配合 `seen` 表去重与 `dlq` 表 `INSERT OR IGNORE`（`dlq_id=sha1(job|file|offset|stage|error)` 确定性幂等键）实现**零丢失、零重复**增量续跑。实测：24000 记录作业中途 SIGKILL 后重启，最终计数与正常执行完全一致（`draft` 自测 `RESUME OK`）。
- **幂等提交与并发重放保护**：提交侧 `(tenant_id, Idempotency-Key)` 与 `job_id+sources`（路径归一化后比较）双维幂等，冲突返回 409/403；重放侧每作业 `asyncio.Lock` 串行化，已重放死信按 `replayed` 标志跳过并计入 `skipped_already_replayed`，绝不二次落盘；重放成功记录 `dlq_records` 相应递减，账目守恒 `total==valid+dup+dlq` 始终成立。
- **下游容错**：ObjectStore 上传（洁净分片与 summary）带 5+ 次指数退避重试与内容哈希 `Idempotency-Key`（写超时未知回执场景下重发不会产生重复对象）；Broker DLQ 发布 5 次退避重试 + 429 `Retry-After` 感知，连续失败进入降级模式（清空积压、周期探测）且只累计错误计数不阻塞作业。
- **缓存降级自愈**：作业详情/汇总读取走 Cache 读穿（短超时 0.6s）；Cache 不可用时立刻回源 SQLite 返回并置 `degraded_cache=true`，写穿失败同样置位；每次请求都会重新尝试 Cache，恢复后自动回到 `degraded_cache=false`；作业状态每次批量提交后延迟失效租户化缓存键，保证最终一致性。

## 4. 五条可核验核心工程声明（C1–C5）

- **C1（流式协议解析与边界防御）**：`streamforge/parser.py` 的 `iter_binary_frames` 实现了 `SFB1`/`SFB2` 双魔数同流混排的跨版本流式拆帧：`_find_magic` 双魔数搜索、`HEADER(" >4sBBHHII")` 18 字节头 + `SFB2` 租户字段校验（长度/UTF-8/字符集）、CRC32 尾验证、`_gunzip_limited` 限幅解压；损坏帧（非法 version/msg_type/tenant_len/字符集、CRC 失败、解压超限、流尾半帧截断）逐一计入 `corrupt_frames` 并经 `_resync()` 搜索下一合法帧边界重同步；`iter_text_records` 三级编码兜底 + 引号感知 KV 解析。缓冲区滑动裁剪保证常驻内存 O(chunk_size)。以上均以 `draft/<ANONYMOUS_CANDIDATE>/test_parser.py`、`test_stage2.py` 共 40+ 断言验证。
- **C2（强杀增量续传、高基数有界去重与并发重放保护）**：`pipeline.JobStorage`（SQLite WAL + 批量事务）持久化 `seen` 去重表（磁盘有界，不随基数涨内存）、`dlq` 死信表（确定性 `dlq_id` 幂等键）、`meta` 计数器/检查点与 `agg` 聚合；`PipelineEngine._run_inner` 恢复时按检查点跳过已提交前缀（`_ResumeStats` 门控防统计双计）并截断 staging 到已提交位；`server.h_replay` 以每作业 `asyncio.Lock` 串行化并发重放，`replayed` 标志防重复落盘。`test_crash_resume.py` 证明 24000 记录强杀重启零丢失零重复。
- **C3（非阻塞异步服务、背压传导与下游未知回执容错）**：`server.py` 全 aiohttp 异步实现，作业引擎三级流水线 + 周期 `sleep(0)` 让出（`pipeline.py` producer/cleaner/writer）；提交接口在 `queue_depth>=queue_capacity` 或 Broker 429（客户端记录 `Retry-After` 冷却窗）时返回 429/503 + 正整数 `Retry-After`，拥塞解除自动恢复 202；对象上传带指数退避与内容哈希 Idempotency-Key 幂等保护；Cache 全链路 0.6s 短超时、失败即降级回源、恢复自愈（`test_degrade.py` 全绿：死 Cache 下 `/health=degraded`、`degraded_cache=true`、作业照常完成）。
- **C4（Stage 2 多租户隔离、优先级调度与老库在线无损迁移）**：`server.py` `_request_tenant/_authorize` 强制 `X-Tenant-ID` 租户边界（跨租户 get/summary/dlq/replay/resume 一律 403，列表按租户过滤，`job_id` 被他租户占用返回 403，Idempotency-Key 按 `(tenant,key)` 维度生效，缓存键租户化）；`PendingPriorityQueue` 实现 high>normal>low 抢占（调度循环先等槽位再出队，`test_upgrade.py` 验证 high 进入 running 时 low 仍 queued）；`Hub._recover` 对 Stage 1 老库原地补齐 `tenant_id/priority` 并接管在途作业（`test_upgrade.py`：40k 记录在途作业跨代无缝续跑至 40000 条全量守恒，老作业可读/可重放/CLI 可 verify）。
- **C5（Node 24 TS CLI 流式核验、诊断与多租户运维）**：`cli/sfctl.ts` 全部子命令支持 `--tenant`（自动附带 `X-Tenant-ID`，跨租户 403/404 映射退出码 4）；`verify` 分页列举 + `ReadableStream` 流式逐行核验洁净对象（重复 event_id、损坏行、守恒、`--full` 重算聚合 1e-3 容差、`--sample N` 全局抽样并如实回报 `objects_scanned/records_scanned`），不一致退出 5；`diagnose` 以 NDJSON 流式写 header→device_summary→分页 dlq_record→anomaly→footer（含 `total_lines/dlq_emitted/consistent/duration_ms`），支持 `--out -` 直写 stdout；退出码完整映射 `0/2/3/4/5`。Windows 下以 `process.exitCode` 自然退出规避多连接强退的 libuv 断言。

## 5. 已知权衡与局限性

- SQLite 单写者模型：作业内 writer 单任务串行提交，跨作业各自独立数据库文件，吞吐足以覆盖目标规模，但未做跨进程并发写优化。
- staging 分片滚动阈值固定 5000 行，极端大字段记录会使单对象偏大（对象存储层无分片大小上限告警）。
- DLQ Broker 发布降级模式下，积压消息在 Broker 长时间不可用时会被丢弃（本地 SQLite 死信表仍完整，可通过重放补发），发布不保证 at-least-once。
- 优先级抢占只在「出队时刻」生效，已在执行的作业不会被中断（契约要求的排队抢占语义，非运行中抢占）。
- 恢复期依赖输入源确定性（文件列表字典序、内容不变）；若源文件在恢复间隔内被外部修改，检查点偏移可能失配（工程上以源不可变假设为前提）。
- `verify --sample N` 为全局累计抽样，不保证分层均匀抽样。
