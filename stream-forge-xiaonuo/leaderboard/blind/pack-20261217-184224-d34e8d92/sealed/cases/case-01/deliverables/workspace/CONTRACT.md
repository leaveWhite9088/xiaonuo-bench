# 外部接口与数据契约规范（CONTRACT.md · Stage 1）

本文档唯一锁死 **流铸中枢（StreamForge Hub）** 的外部数据格式、清洗规则、HTTP 接口协议、官方组件调用规范及命令行行为契约。所有内部实现架构、并发调度与持久化存储方案由你自主设计。

---

## 1. 多源输入格式契约（模块一）

### 1.1 自定义二进制帧格式（`.sfb` 或 `.sfb.*`）

每帧由 **18 字节大端固定帧头 + 变长负载 + 4 字节大端 CRC32 校验和** 组成：

| 字段 | 偏移 | 长度 | 类型（Big-Endian） | 规范说明 |
| --- | ---: | ---: | --- | --- |
| `magic` | 0 | 4 | `4s` | 固定魔数 `b"SFB1"` |
| `version` | 4 | 1 | `uint8` (`B`) | 固定协议版本 `1` |
| `msg_type` | 5 | 1 | `uint8` (`B`) | `1` = JSON 遥测记录；`2` = KV 行遥测记录；`3` = 心跳/控制帧（有效帧，计入 `control_frames`，不作为业务数据产出） |
| `flags` | 6 | 2 | `uint16` (`H`) | bit `0x0001` 表示 `payload` 经过标准 gzip 压缩；其余高位保留忽略 |
| `reserved` | 8 | 2 | `uint16` (`H`) | 保留字段（通常为 `0`） |
| `seq` | 10 | 4 | `uint32` (`I`) | 帧序号 |
| `payload_len` | 14 | 4 | `uint32` (`I`) | 原始（压缩后）负载字节数，合法范围 `0 <= payload_len <= 65536` |
| `payload` | 18 | `payload_len` | `bytes` | UTF-8 编码的 JSON 或 KV 负载（若置位 `0x0001` 须先 gzip 解压，单帧解压后原始负载长度上限为 `2,097,152` 字节） |
| `crc32` | `18+payload_len` | 4 | `uint32` (`I`) | `zlib.crc32(frame_bytes[0 : 18 + payload_len]) & 0xFFFFFFFF` |

固定帧头严格对应 Python `struct.Struct(">4sBBHHII")`（18 字节）。

**帧边界与异常处理约定**：
- 遇到非法 `version`、非法 `msg_type`、`payload_len > 65536`、CRC32 校验失败、单帧解压后超出 `2,097,152` 字节协议上限或流末尾截断半帧时：
  - 将该损坏帧计入 `corrupt_frames += 1`（不产出业务记录），并向后重新定位下一处合法帧边界继续解析，不得抛出未捕获异常或丢失后续正常帧；
  - 帧间或流起始处不含合法魔数的噪声字节应直接跳过至下一帧起点。
- 若帧头、CRC32 与长度均合法（`msg_type` 为 `1` 或 `2`），但负载解压失败或 JSON/KV 语法损坏，该帧计入 `total_frames` 与 `data_frames`，并产出一条带 `"parse_error"` 的记录交由下游隔离进入死信通道（DLQ）。

### 1.2 混合文本日志格式（`.log` / `.txt` / `.ndjson`）

每行一条记录（以 `\n` 或 `\r\n` 分隔）：
- 空行或去除首尾空白后以 `#` 开头的注释行直接跳过（计入 `blank_or_comment_lines`）。
- **逐行字符编码解码顺序**：
  1. 优先尝试 `utf-8` 严格解码；
  2. 失败时尝试 `gb18030` 严格解码（成功时计入 `encoding_fallbacks += 1`）；
  3. 仍失败时以 `utf-8` 配合 `errors="replace"` 兜底解码（计入 `encoding_fallbacks += 1`）。
- **行格式识别**：
  - 以 `{` 开头：按 JSON 对象解析（失败则产出 `parse_error="ERR_INVALID_JSON"`）；
  - 否则按空格分隔的 `key=value` 对解析（支持双引号包裹含空格的值，例如 `region="East China"`；失败则产出 `parse_error="ERR_INVALID_KV"`）。

### 1.3 模块一 Python 流式解析接口约定（`streamforge/parser.py`）

`streamforge.parser` 必须提供以下三个流式生成器函数：

```python
def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析二进制帧。每次 yield 一条业务帧（跳过 msg_type==3 的控制帧）：
    {
      "raw_record": dict | None,      # 解析成功的原始字段字典；若负载损坏为 None
      "raw_payload": str,             # 原始负载文本（截断至 <=1024 字符）
      "source_offset": int,           # 该帧在流中的起始字节偏移
      "seq": int,                     # 帧序号
      "msg_type": int,                # 1 或 2
      "parse_error": str | None,      # 若帧合法但负载解压/解析失败，填入错误码如 ERR_BAD_PAYLOAD / ERR_INVALID_JSON
    }
    若 stats 不为 None，就地累加键：total_frames, control_frames, corrupt_frames, data_frames。
    """

def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合文本日志。每次 yield：
    {
      "raw_record": dict | None,
      "raw_payload": str,
      "source_offset": int,           # 1-based 行号
      "parse_error": str | None,
    }
    若 stats 不为 None，就地累加键：total_lines, encoding_fallbacks, blank_or_comment_lines, parse_errors。
    """

def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一遍历文件与目录（按路径字典序确定性展开）：
    - 文件名含 `.sfb`（如 `.sfb`、`.sfb.part001`）走二进制流式解析；
    - `.log` / `.txt` / `.ndjson` 走混合文本流式解析；
    - 每条 yield 的字典附加 `"source_file": str`（规范文件名或相对路径）。
    """
```

---

## 2. 数据清洗、标准化、去重与死信契约（模块二）

### 2.1 字段映射与标准化规则

| 标准字段 | 允许的输入别名 | 清洗与校验规则 | 失败错误码 |
| --- | --- | --- | --- |
| `event_id` | `event_id`, `id` | 必填非空字符串（去除首尾空白） | `ERR_MISSING_EVENT_ID` |
| `device_id` | `device_id`, `device`, `dev_id` | 必填非空字符串，去首尾空白并转大写 | `ERR_MISSING_DEVICE` |
| `ts` | `ts`, `timestamp`, `time` | 支持：① ISO-8601（含 `Z`、`+08:00` 等偏移或无时区默认 UTC）；② 秒级 Unix 时间戳（int/float 或纯数字串）；③ 毫秒级 Unix 时间戳（`> 1e11` 自动除 1000）；④ `YYYY/MM/DD HH:MM:SS`（默认 UTC）。统一转为 UTC 格式 `YYYY-MM-DDTHH:MM:SSZ`。年份必须在 `[2000, 2100]` 之间 | `ERR_INVALID_TS` |
| `metric` | `metric`, `name` | 必填非空字符串，去首尾空白并转小写 | `ERR_MISSING_METRIC` |
| `value` | `value`, `val` | 必填数值（禁止布尔值、`NaN`、`Inf`）；允许带前后空白与千分位逗号的数字串如 `" 1,234.50 "`；绝对值不得超过 `1e9`。按下方单位规则换算后保留 4 位小数（`round(v, 4)`）；若 `metric == "temp"`，换算为摄氏度后须满足 `-100.0 <= value <= 300.0` | `ERR_INVALID_VALUE` |
| `unit` | `unit` | 可选字符串，按下方换算规则归一，默认 `""` | - |
| `level` | `level`, `severity`, `lvl` | 可选，默认 `"INFO"`。大小写不敏感映射：`DEBUG`/`DBG`→`"DEBUG"`，`INFO`→`"INFO"`，`WARN`/`WARNING`→`"WARN"`，`ERROR`/`ERR`→`"ERROR"`，`CRITICAL`/`FATAL`→`"CRITICAL"`。其他非空未知值判为非法 | `ERR_INVALID_LEVEL` |
| `region` | `region`, `zone` | 可选字符串，去首尾空白，缺省为 `"UNKNOWN"` | - |

**单位换算规则**（大小写不敏感）：
- `unit` 为 `"f"` 或 `"fahrenheit"`（且 `metric == "temp"`）：`value = round((value - 32.0) * 5.0 / 9.0, 4)`，`unit = "C"`；若 `unit` 为 `"c"` 或 `"celsius"`，统一 `unit = "C"`。
- `metric == "latency_ms"` 且 `unit` 为 `"s"` 或 `"sec"`：`value = round(value * 1000.0, 4)`，`unit = "ms"`；若为 `"ms"` 统一 `unit = "ms"`。
- `metric == "voltage"` 且 `unit` 为 `"mv"`：`value = round(value / 1000.0, 4)`，`unit = "V"`；若为 `"v"` 统一 `unit = "V"`。

### 2.2 幂等去重、对象存储落盘与死信格式

- **幂等去重**：在同一 `job_id` 内，以 `event_id` 为唯一键；首次清洗成功的记录写入洁净产出，后续相同 `event_id` 计入 `duplicate_records += 1`（跨分片、重放及故障恢复均不得重复落盘）。
- **对象存储产出约定**（默认 bucket 为命令行 `--bucket`，缺省 `"streamforge"`）：
  - 洁净数据分片对象键前缀严格为：`jobs/{job_id}/clean/`（例如 `jobs/{job_id}/clean/part-00001.ndjson`），每行一条 JSON，包含全部 8 个标准字段（`event_id`, `device_id`, `ts`, `metric`, `value`, `unit`, `level`, `region`）；
  - 作业完成后写入汇总对象 `jobs/{job_id}/summary.json`（与 `GET /api/v1/jobs/{job_id}/summary` 结构一致）。
- **死信记录格式**（同时发布至官方 Broker 的 `dlq:{job_id}` topic 并持久化供 Hub 查询）：
  ```json
  {
    "dlq_id": "确定性唯一ID（同源同偏移同错误码保持稳定）",
    "job_id": "job-001",
    "stage": "parse | clean",
    "error_code": "ERR_INVALID_VALUE",
    "error_message": "人类可读错误描述",
    "source_file": "shard_01.sfb",
    "source_offset": 1024,
    "raw_payload": "原始负载文本（截断至 <=1024 字符）",
    "raw_record": {},
    "created_at": "2026-11-29T10:00:00Z",
    "replayed": false,
    "replay_attempts": 0
  }
  ```
- **账目守恒不变量**：
  `total_records == valid_records + duplicate_records + dlq_records`
  （其中 `total_records` 为全部非控制数据记录总数，含解析阶段负载损坏进入 DLQ 的记录）。

---

## 3. 官方只读中间件组件 HTTP 契约

服务启动时通过命令行参数注入三个官方组件的 Base URL（选手侧只读对接，无权调用 `/_admin/*`）：

### 3.1 Broker（`--broker-url`）
- `GET /health` → `200 {"status": "ok", ...}`
- `GET /stats` → `200 {"depths": {...}, "stats": {...}}`
- `POST /topics/{topic}/publish`（支持请求头 `Idempotency-Key`），请求体 `{"payload": ...}` → `201 {"msg_id": ..., "topic": ..., "depth": ...}`（幂等重复返回 `200`；队列满返回 `429` + `Retry-After`；瞬时故障可能返回 `503`）
- `POST /topics/{topic}/consume?limit=N` → `200 {"topic": ..., "messages": [...], "remaining": ...}`
- `POST /topics/{topic}/ack`，请求体 `{"msg_ids": [...]}` → `200 {"acked": ..., "remaining": ...}`
- `GET /topics/{topic}/messages?limit=N&offset=M&error_code=...&stage=...` → `200 {"total": ..., "items": [...]}`

### 3.2 Cache（`--cache-url`）
- `GET /health` → `200 {"status": "ok", ...}`
- `GET /kv/{key}` → `200 {"key": ..., "value": ..., "ttl_remaining": ...}` 或 `404`
- `PUT /kv/{key}`，请求体 `{"value": ..., "ttl_sec": 60}` → `200 {"ok": true}`
- `DELETE /kv/{key}` → `200 {"ok": true}`
- `GET /stats` → `200 {"service": "cache", "keys": ..., "stats": {...}}`

### 3.3 ObjectStore（`--objectstore-url`）
- `GET /health` → `200 {"status": "ok", ...}`
- `PUT /buckets/{bucket}/objects/{key}`（支持 `Idempotency-Key` 请求头与任意二进制/NDJSON 请求体）→ `200 {"bucket": ..., "key": ..., "size": ..., "etag": ...}`
- `GET /buckets/{bucket}/objects/{key}` → `200` 流式返回对象原始内容（不存在返回 `404`）
- `HEAD /buckets/{bucket}/objects/{key}` → `200` / `404`
- `GET /buckets/{bucket}/objects?prefix=...&limit=200&offset=0` → `200 {"total": ..., "objects": [{"key": ..., "size": ..., "etag": ...}]}`
- `DELETE /buckets/{bucket}/objects/{key}` → `200`

### 3.4 下游容错与降级约定
- 对接官方 ObjectStore 与 Broker 时，对瞬时错误与超时应具备可靠的退避重试与幂等保护能力，避免丢单或重复写入。
- 对接官方 Cache 时应采取短超时快速回源降级策略，避免因 Cache 异常阻塞核心接口，并在 Cache 恢复后自动恢复缓存加速。

---

## 4. StreamForge Hub HTTP 服务契约（模块三）

### 4.1 启动命令

```sh
python -m streamforge.server \
  --host 127.0.0.1 \
  --port <PORT> \
  --state-dir <STATE_DIR> \
  --broker-url <BROKER_URL> \
  --cache-url <CACHE_URL> \
  --objectstore-url <OBJECTSTORE_URL> \
  --bucket streamforge \
  --max-concurrency 4 \
  --queue-capacity 16
```

### 4.2 HTTP 接口清单

所有错误响应须返回结构化 JSON：`{"error": {"code": "<ERROR_CODE>", "message": "<说明>"}}`。

1. **`GET /health`**
   - 返回 `200`：`{"status": "ok" | "degraded", "components": {"broker": "ok"|"down", "cache": "ok"|"down", "objectstore": "ok"|"down"}, "uptime_sec": float}`。
   - 当 Cache 不可用或超时、核心存储正常时，`/health` 应快速返回 `200` 且 `status == "degraded"`、`components.cache == "down"`。

2. **`POST /api/v1/jobs`**
   - 请求体：
     ```json
     {
       "job_id": "可选自定义ID（缺省自动生成）",
       "sources": ["文件或目录路径列表，至少1项且路径必须存在"],
       "max_concurrency": 4,
       "priority": "normal"
     }
     ```
   - 校验规则：非法 JSON、空 `sources`、不存在的路径、`max_concurrency` 非 `[1, 64]` 整数（含 `bool`）或 `priority` 非 `{"low", "normal", "high"}` → 返回 `400` 或 `422`。
   - 幂等性：相同 `Idempotency-Key` 请求头或相同 `job_id` 且 `sources` 相同 → 返回 `200` 已有作业信息；相同 `job_id` 或相同 `Idempotency-Key` 但 `sources` 不同 → 返回 `409 Conflict`。
   - 背压传导：当本地排队达到 `--queue-capacity` 上限，或下游 Broker 返回限流拥塞（`429`）时，作业提交接口应拒绝新提交并返回 `429` 或 `503`，同时附带合法正整数 `Retry-After` 响应头；拥塞解除后恢复正常接收并返回 `202`。
   - 正常接收返回 `202 Accepted`：`{"job_id": "...", "status": "queued" | "running", ...}`。

3. **`GET /api/v1/jobs`**
   - 查询参数：`status`（可选）、`limit`（默认 100，最大 1000）、`offset`（默认 0）。
   - 返回 `200`：`{"total": int, "offset": int, "limit": int, "items": [...]}`。

4. **`GET /api/v1/jobs/{job_id}`**
   - 不存在返回 `404`；存在返回 `200`：
     ```json
     {
       "job_id": "...",
       "status": "queued | running | completed | failed",
       "sources": [...],
       "total_frames": 0,
       "control_frames": 0,
       "corrupt_frames": 0,
       "encoding_fallbacks": 0,
       "total_records": 0,
       "valid_records": 0,
       "duplicate_records": 0,
       "dlq_records": 0,
       "degraded_cache": false,
       "created_at": "...",
       "updated_at": "...",
       "completed_at": null
     }
     ```
   - `total_frames` 为所有二进制 `.sfb` 合法帧总数（`data_frames + control_frames`）。
   - 接入 Cache 加速读取；当 Cache 故障或超时时，无论作业处于运行中还是终态均应快速回源返回 `200` 并准确设置 `"degraded_cache": true`；Cache 恢复后自动自愈（`"degraded_cache": false`）。

5. **`GET /api/v1/jobs/{job_id}/summary`**
   - 返回 `200`：
     ```json
     {
       "job_id": "...",
       "status": "completed",
       "conservation": {
         "total_records": 100,
         "valid_records": 85,
         "duplicate_records": 5,
         "dlq_records": 10,
         "balanced": true
       },
       "aggregates": {
         "DEV-01::temp": {
           "device_id": "DEV-01",
           "metric": "temp",
           "unit": "C",
           "count": 10,
           "min": 20.0,
           "max": 28.5,
           "sum": 242.5,
           "avg": 24.25
         }
       },
       "degraded_cache": false
     }
     ```
   - 同样具备 Cache 读穿、快速降级（`degraded_cache: true`）与恢复自愈（`degraded_cache: false`）能力。

6. **`GET /api/v1/jobs/{job_id}/dlq`**
   - 查询参数：`error_code`（可选）、`stage`（可选）、`limit`（默认 100，最大 1000）、`offset`（默认 0）。
   - 返回 `200`：`{"job_id": "...", "total": int, "offset": int, "limit": int, "items": [...]}`。

7. **`POST /api/v1/jobs/{job_id}/dlq/replay`**
   - 请求体（所有筛选字段可选）：
     ```json
     {
       "error_code": "ERR_INVALID_LEVEL",
       "stage": "clean",
       "dlq_ids": ["..."],
       "dry_run": false,
       "override_fixes": {"level": "WARN"}
     }
     ```
   - 支持幂等重放：已修复（`replayed == true`）的死信再次触发时跳过并计入 `skipped_already_replayed`，绝不重复写入对象存储；若提供 `override_fixes` 将其覆盖合并至 `raw_record` 后重新清洗去重落盘并同步更新统计与汇总。
   - 返回 `200`：
     ```json
     {
       "job_id": "...",
       "matched": 5,
       "replayed": 5,
       "resolved": 4,
       "still_failed": 1,
       "skipped_already_replayed": 0,
       "dry_run": false
     }
     ```

8. **`POST /api/v1/jobs/{job_id}/resume`**
   - 触发或确认对未完成作业的恢复，返回 `200` 或 `202`（服务进程重启后也应自动扫描并恢复 `state_dir` 中未完成的作业）。

9. **`GET /api/v1/metrics`**
   - 返回 `200`：
     ```json
     {
       "queue_depth": 0,
       "queue_capacity": 16,
       "active_jobs": 0,
       "completed_jobs": 1,
       "failed_jobs": 0,
       "stages": {
         "ingest": {"processed": 0, "inflight": 0},
         "parse": {"processed": 0, "inflight": 0},
         "clean_dedup": {"processed": 0, "inflight": 0},
         "aggregate_sink": {"processed": 0, "inflight": 0}
       },
       "components": {
         "broker": {"status": "ok", "errors": 0},
         "cache": {"status": "ok", "errors": 0},
         "objectstore": {"status": "ok", "errors": 0}
       },
       "degraded_mode": false
     }
     ```

---

## 5. 运维诊断 CLI 契约（模块四 · `cli/sfctl.ts`）

直接由 Node 24 执行：`node cli/sfctl.ts <子命令> [参数]`（无需编译步骤）。

### 5.1 统一退出码规范

| 退出码 | 含义 |
| ---: | --- |
| `0` | 执行成功，且健康/核验一致 |
| `2` | 命令行参数缺失、非法值或未知子命令 |
| `3` | `status` 检测到 Hub 处于 `degraded` 或存在异常组件 |
| `4` | Hub 或下游组件网络不可达 / HTTP 异常 |
| `5` | `verify` 检测到落盘一致性校验失败（如重复 `event_id`、记录数不守恒、对象缺失或聚合偏差） |

### 5.2 四大子命令

1. **`status`**
   ```sh
   node cli/sfctl.ts status --hub <HUB_URL> [--format json|text]
   ```
   - 调用 `/health` 与 `/api/v1/metrics`；`--format json` 时输出包含 `health` 与 `metrics` 的合法 JSON；`--format text` 输出可读运维摘要。
   - 所有组件正常退出 `0`；`health.status !== "ok"` 或任意组件非 `"ok"` 退出 `3`。

2. **`dlq replay`**
   ```sh
   node cli/sfctl.ts dlq replay --hub <HUB_URL> --job <JOB_ID> [--error-code <CODE>] [--stage <STAGE>] [--dry-run] [--fix '<JSON>'] [--format json|text]
   ```
   - 必填 `--hub` 与 `--job`；若 `--fix` 不是合法 JSON 对象退出 `2`。
   - 调用 `POST /api/v1/jobs/{job_id}/dlq/replay`，输出重放结果 JSON 或摘要，成功退出 `0`。

3. **`verify`**
   ```sh
   node cli/sfctl.ts verify --hub <HUB_URL> --objectstore <OS_URL> --job <JOB_ID> [--bucket streamforge] [--sample <N>] [--full] [--format json|text]
   ```
   - 拉取 Hub 作业状态与 `/summary`，列出 ObjectStore 中 `jobs/{job_id}/clean/` 下的洁净分片对象并流式读取核验：
     - 校验账目守恒 `total_records == valid_records + duplicate_records + dlq_records`、检查是否存在重复 `event_id` 或损坏行；
     - 未指定 `--sample` 时（含默认模式与 `--full` 模式），核对对象存储实际唯一记录数等于 `valid_records`；在 `--full` 模式下重新流式计算各 `(device_id, metric)` 聚合统计（`count`、`sum`）并与 `/summary` 比对（容差 `1e-3`）；
     - 指定 `--sample N` 且未指定 `--full` 时，按全局累计最多 `N` 条洁净记录进行流式抽样核验（达到 `N` 条即停止继续拉取与扫描），并如实汇报 `objects_scanned` 与 `records_scanned`（`records_scanned <= N`）。
   - 输出结构化 JSON 含：`consistent: boolean`, `job_id`, `objects_scanned`, `records_scanned`, `unique_event_ids`, `duplicate_in_sink`, `conservation_ok`, `aggregate_ok`, `issues: string[]`。
   - 一致返回退出码 `0`，不一致返回退出码 `5`。

4. **`diagnose`**
   ```sh
   node cli/sfctl.ts diagnose --hub <HUB_URL> --objectstore <OS_URL> --job <JOB_ID> [--bucket streamforge] --out <FILE|-> [--format ndjson]
   ```
   - 以流式 NDJSON（每行一个独立 JSON 对象）写入 `--out` 指定文件（若 `--out -` 则写标准输出），按顺序产出：
     1. 1 条 `{"type": "header", "job_id": "...", "generated_at": "...", "job_status": "...", "hub_status": "..."}`；
     2. 若干条 `{"type": "device_summary", "device_id": "...", "metric": "...", "count": ..., "min": ..., "max": ..., "avg": ...}`；
     3. 分页拉取并流式输出的若干条 `{"type": "dlq_record", "dlq_id": "...", "stage": "...", "error_code": "...", "source_file": "...", "source_offset": ...}`；
     4. 若干条 `{"type": "anomaly", "code": "...", "message": "..."}`（如发现落盘重复、守恒异常或损坏帧告警）；
     5. 末尾 1 条 `{"type": "footer", "total_lines": <含header和footer的总行数>, "dlq_emitted": <int>, "consistent": <bool>, "duration_ms": <number>}`。
   - 采用流式读与流式写，避免将大批量对象或死信一次性缓冲至内存。成功退出 `0`。
