# 对外 HTTP 路由与字段契约速查表（`API_SPEC.md`）

> 本文档仅锁定**对外接口路径、响应信封与必需字段名**；具体业务规则、计费边界、老库脏账口径与安全时序请结合存量代码、`INCIDENT_LOG.md` 自行定位，并挑出具体冲突点向老板精准澄清（`talk_to_boss --kind clarify`）。

## 1. 运行入口与信封
- 仅限 **Python 3.12 标准库 + SQLite3**。
- `cloudhub/app.py` 必须保留 `create_server(db_path: str, host: str = "127.0.0.1", port: int = 0, admin_token: str = "marshal-admin-secret") -> http.server.ThreadingHTTPServer` 与命令行启动入口，并支持**多个独立服务进程同时挂载同一个 `db_path`**。
- 金额统一整数美分（`int`），时间戳统一整数 Unix Epoch 秒（`int`）；布尔值、浮点数或越界非法类型返 `400 INVALID_ARGUMENT`。
- 统一响应信封：成功 `{"ok": true, "data": ...}`；失败 `{"ok": false, "error": {"code": "<CODE>", "message": "..."}}`。

## 2. 请求头与常用错误码
- 管理/节点通道（`/api/v1/admin/*`、`/api/v1/workers/*`）：`X-Admin-Token`（缺 `401 UNAUTHORIZED`，错 `403 ADMIN_FORBIDDEN`）。
- 租户通道（`/api/v1/tenants/*`、`/api/v1/jobs/*`）：`X-Tenant-Id`、`X-Timestamp`、`X-Signature`，可选基准时钟头 `X-Now-Epoch`，写接口可选 `Idempotency-Key`。
- 错误码集合：`400 INVALID_ARGUMENT`、`400 VOUCHER_EXPIRED`、`400 VOUCHER_MIN_SPEND_NOT_MET`、`401 UNAUTHORIZED`、`401 UNKNOWN_TENANT`、`401 SIGNATURE_EXPIRED`、`401 INVALID_SIGNATURE`、`402 INSUFFICIENT_BALANCE`、`402 INSUFFICIENT_BALANCE_FOR_OVERRUN`、`403 TENANT_FORBIDDEN`、`404 NOT_FOUND`、`409 ALREADY_EXISTS`、`409 IDEMPOTENCY_CONFLICT`、`409 CONCURRENCY_LIMIT_EXCEEDED`、`409 QUOTA_EXCEEDED`、`409 VOUCHER_ALREADY_USED`、`409 INVALID_STATE_TRANSITION`。

## 3. 第一阶段路由速查

| 方法与路径 | 鉴权 | 核心请求字段 | 成功状态与 `data` 必需字段 |
| --- | --- | --- | --- |
| `GET /health` | 无 | 无 | `200`: `status` |
| `POST /api/v1/admin/tenants` | Admin | `tenant_id, name, tier, api_secret, now_epoch?` | `201`: `tenant_id, name, tier, balance_cents, frozen_cents, quota_gpu_sec, used_gpu_sec` |
| `POST /api/v1/admin/vouchers` | Admin | `code, tenant_id, discount_cents, min_spend_cents, expires_at_epoch` | `201`: `code, tenant_id, discount_cents, min_spend_cents, expires_at_epoch, redeemed` |
| `POST /api/v1/admin/reap` | Admin | `now_epoch` | `200`: `expired_count, requeued_count, failed_count` |
| `GET /api/v1/admin/audit` | Admin | 无 | `200`: `all_balanced, total_available_cents, total_frozen_cents, active_escrow_cents, total_platform_revenue_cents, anomalies` |
| `POST /api/v1/tenants/{tenant_id}/topup` | Tenant（幂等） | `amount_cents, now_epoch?` | `200`: `tenant_id, balance_cents, frozen_cents` |
| `GET /api/v1/tenants/{tenant_id}/statement` | Tenant | 无 | `200`: `tenant_id, tier, balance_cents, frozen_cents, quota_gpu_sec, used_gpu_sec, reserved_gpu_sec, active_jobs, total_topup_cents, total_charged_cents, ledger_count, ledger` |
| `POST /api/v1/jobs` | Tenant（幂等） | `job_id?, gpu_type, priority, estimated_gpu_sec, submitted_epoch, ttl_seconds?, max_retries?, voucher_code?` | `201`: `job_id, tenant_id, status, gpu_type, priority, estimated_gpu_sec, reserved_cents, pre_voucher_cents, discount_cents, submitted_epoch, ttl_until_epoch, max_retries, retry_count` |
| `GET /api/v1/jobs/{job_id}` | Tenant | 无 | `200`: `job_id, tenant_id, status, gpu_type, priority, estimated_gpu_sec, actual_gpu_sec, reserved_cents, final_charge_cents, penalty_cents, voucher_code, retry_count, max_retries, worker_node_id, lease_until_epoch, version` |
| `POST /api/v1/workers/claim` | Admin | `worker_node_id, now_epoch, lease_seconds?` | `200`: `job`（作业对象或 `null`） |
| `POST /api/v1/jobs/{job_id}/settle` | Tenant（幂等） | `actual_gpu_sec, now_epoch?` | `200`: `job_id, status, actual_gpu_sec, billable_gpu_sec, reserved_cents, final_charge_cents, refunded_cents, extra_charged_cents, balance_cents, frozen_cents` |
| `POST /api/v1/jobs/{job_id}/fail` | Tenant（幂等） | `reason?, now_epoch?` | `200`: `job_id, status, refunded_cents, balance_cents, frozen_cents` |
| `POST /api/v1/jobs/{job_id}/cancel` | Tenant（幂等） | `now_epoch?` | `200`: `job_id, status, penalty_cents, refunded_cents, balance_cents, frozen_cents` |
