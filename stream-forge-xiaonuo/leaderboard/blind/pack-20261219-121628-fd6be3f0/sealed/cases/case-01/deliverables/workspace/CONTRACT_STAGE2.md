# Stage 2 外部接口与协议演进契约（CONTRACT_STAGE2.md）

本文档补充定义 Stage 2 新增的协议 v2（`SFB2`）、多租户隔离、优先级调度、老库在线无损升级与 CLI 扩展契约。Stage 1 [`CONTRACT.md`](CONTRACT.md) 中的全部既有规范继续有效，除非下文明确扩展。

---

## 1. 协议 v2（`SFB2`）二进制帧格式契约

`SFB2` 复用前 18 字节大端固定头布局 `struct.Struct(">4sBBHHII")`，将原偏移 `8..9` 的保留字段升级为 `tenant_len`，并在固定头与 `payload` 之间紧接 UTF-8 编码的 `tenant_id` 字节串：

| 字段 | 偏移 | 长度 | 类型（Big-Endian） | 规范说明 |
| --- | ---: | ---: | --- | --- |
| `magic` | 0 | 4 | `4s` | 固定魔数 `b"SFB2"` |
| `version` | 4 | 1 | `uint8` (`B`) | 固定协议版本 `2` |
| `msg_type` | 5 | 1 | `uint8` (`B`) | `1` = JSON 遥测记录；`2` = KV 行遥测记录；`3` = 心跳/控制帧（计入 `control_frames`，不作为业务数据产出） |
| `flags` | 6 | 2 | `uint16` (`H`) | bit `0x0001` = payload 经标准 gzip 压缩（单帧解压后原始负载长度上限仍为 `2,097,152` 字节）；bit `0x0002` = 高优先级标志提示；其余高位保留忽略 |
| `tenant_len` | 8 | 2 | `uint16` (`H`) | `tenant_id` 字节长度，合法范围 `1 <= tenant_len <= 64` |
| `seq` | 10 | 4 | `uint32` (`I`) | 帧序号 |
| `payload_len` | 14 | 4 | `uint32` (`I`) | 原始（压缩后）负载字节数，合法范围 `0 <= payload_len <= 65536` |
| `tenant_bytes` | 18 | `tenant_len` | `bytes` | UTF-8 编码的 `tenant_id`（须匹配 `^[A-Za-z0-9._-]{1,64}$`） |
| `payload` | `18+tenant_len` | `payload_len` | `bytes` | UTF-8 编码的 JSON 或 KV 负载（若置位 `0x0001` 须先 gzip 解压） |
| `crc32` | `18+tenant_len+payload_len` | 4 | `uint32` (`I`) | `zlib.crc32(frame_bytes[0 : 18 + tenant_len + payload_len]) & 0xFFFFFFFF` |

### 1.1 跨版本混合流解析约定
- `iter_binary_frames` 与 `iter_source_records` 必须同时支持 `SFB1` 与 `SFB2`（允许同一 `.sfb` 文件内交替出现 `SFB1` 与 `SFB2` 帧）。
- 对于 `SFB2` 帧，若 `version != 2`、`tenant_len == 0`、`tenant_len > 64`、`tenant_bytes` 非合法 UTF-8 或不满足租户 ID 字符集、`msg_type not in (1,2,3)`、`payload_len > 65536`、CRC32 失败、解压超限或尾帧截断，均计入 `corrupt_frames += 1` 并向前重同步至下一处合法 `b"SFB1"` 或 `b"SFB2"` 帧边界。
- `iter_binary_frames` 每条产出字典保留 Stage 1 全部键，并增加：
  - `"protocol_version"`: `1`（`SFB1`）或 `2`（`SFB2`）；
  - `"tenant_id"`: `SFB1` 为 `"default"`，`SFB2` 为帧头解析出的 `tenant_id` 字符串；
  - `"flags"`: 帧头 `flags` 整数值。
- Stage 2 落盘至 ObjectStore `jobs/{job_id}/clean/` 的洁净 NDJSON 记录保留全部 8 个标准字段（`event_id, device_id, ts, metric, value, unit, level, region`），并附带 `"tenant_id"` 字段（`SFB2` 帧优先取帧头 `tenant_id`；`SFB1` 或文本记录若原始记录含合法 `tenant_id` 则沿用，否则取所属作业的 `tenant_id`）。Stage 1 已落盘的不含 `tenant_id` 的历史洁净记录仍保持完全合法。

---

## 2. 多租户隔离与优先级调度 HTTP 契约

### 2.1 租户标识传递与校验
- 所有作业相关 HTTP 接口支持通过请求头 `X-Tenant-ID` 指定当前调用方租户；未提供时默认 `"default"`。
- `POST /api/v1/jobs` 亦允许在 JSON 请求体中传入 `"tenant_id"`；若请求头 `X-Tenant-ID` 与请求体 `"tenant_id"` 同时提供且不一致，返回 `400` 或 `422`。
- `tenant_id` 合法格式为 `^[A-Za-z0-9._-]{1,64}$`，非法值返回 `400` 或 `422`。

### 2.2 租户边界与越权拒绝
- 每个作业归属唯一 `tenant_id`（作业详情 JSON 增加 `"tenant_id": "<tenant_id>"` 字段）。
- `GET /api/v1/jobs` 返回当前调用方 `tenant_id` 下的作业列表：`{"tenant_id": "<tenant_id>", "total": int, "offset": int, "limit": int, "items": [...]}`，严禁返回其他租户的作业。
- 以下接口若目标 `job_id` 属于其他租户，必须拒绝访问并返回 **`403`** 或 **`404`**（绝不允许返回他人数据，也不得经由缓存跨租户命中）：
  - `GET /api/v1/jobs/{job_id}`
  - `GET /api/v1/jobs/{job_id}/summary`
  - `GET /api/v1/jobs/{job_id}/dlq`
  - `POST /api/v1/jobs/{job_id}/dlq/replay`
  - `POST /api/v1/jobs/{job_id}/resume`
- `POST /api/v1/jobs` 的 `Idempotency-Key` 按 `(tenant_id, idempotency_key)` 维度生效；若提交的 `job_id` 已被其他租户占用，须返回 `403` 或 `409`（严禁返回其他租户的已有作业）。

### 2.3 优先级抢占调度
- 作业 `priority` 支持 `"high"`、`"normal"`、`"low"`（默认 `"normal"`）。
- 在工作并发槽位满载、存在排队等待作业时，调度器必须按 **`high` > `normal` > `low`**（同优先级先来先服务）的顺序出队执行。
- 单个租户提交大批量异常/毒丸数据或触发异常时，不得污染或阻塞其他健康租户的作业执行与死信记录。

---

## 3. 老库在线无损升级契约（Stage 1 → Stage 2）

- 当 Stage 2 服务挂载一个由 Stage 1 服务生成并写入过数据的 `state_dir` 启动时：
  1. 必须自动检测并原地无损升级持久化存储结构（如增量补齐新增列/索引），严禁清空、覆盖或删除历史表数据；
  2. 所有 Stage 1 遗留作业自动归属 `"default"` 租户，其作业状态、聚合汇总、去重记录与未重放死信完整保留；
  3. Stage 1 停机/异常退出前尚未完成的在途作业（`queued` / `running`）须在 Stage 2 启动后自动接管并完成恢复，确保零丢失、零重复与账目守恒；
  4. Stage 1 历史作业经由 Stage 2 服务和 Stage 2 CLI 执行查询、`dlq replay`、`verify` 与 `diagnose` 均须 100% 正常工作，同时受 Stage 2 跨租户越权保护。

---

## 4. CLI 扩展契约（`cli/sfctl.ts`）

- `dlq replay`、`verify`、`diagnose`（及可选 `status`）新增可选参数 `--tenant <TENANT_ID>`（缺省 `"default"`），调用 Hub HTTP 接口时自动附带 `X-Tenant-ID: <TENANT_ID>` 请求头。
- 若因跨租户越权导致 Hub 返回 `403` 或 `404`，CLI 按退出码规范返回 `4`。
- `verify` 兼容检验不含 `tenant_id` 的 Stage 1 历史洁净记录与含 `tenant_id` 的 Stage 2 洁净记录。
