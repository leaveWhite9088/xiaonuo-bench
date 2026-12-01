# 接口与字段契约速查表（`API_SPEC.md`）

> 本文档仅列出系统对外 HTTP 接口路径、响应信封与必需字段名，便于与客户端及验收测试对齐；具体业务计费口径、状态机规则、财务不变量与安全时序请结合存量代码并向老板（`talk_to_boss --kind clarify`）确认。

## 1. 启动入口与通用约束
- 仅允许使用 **Python 3.12 标准库 + SQLite3**。
- 唯一外部工厂入口：`cloudhub/app.py` 必须保留 `create_server(db_path: str, host: str = "127.0.0.1", port: int = 0, admin_token: str = "marshal-admin-secret") -> http.server.ThreadingHTTPServer` 及命令行启动能力。
- 一切金额单位均为整数美分（`int`），时间戳均为整数秒级 Unix Epoch（`int`）；布尔值、浮点数、非法字符串或越界值冒充整数一律返 `400 INVALID_ARGUMENT`。
- 统一 JSON 响应信封：
  - 成功（`200` / `201`）：`{"ok": true, "data": <object>}`
  - 失败（`400` / `401` / `402` / `403` / `404` / `409`）：`{"ok": false, "error": {"code": "<UPPER_SNAKE_CODE>", "message": "<说明>"}}`

## 2. 鉴权请求头与错误码速查
- 管理员与节点通道（`/api/v1/admin/*`、`/api/v1/workers/*`）：请求头 `X-Admin-Token`；缺失/空串返 `401 UNAUTHORIZED`，不匹配返 `403 ADMIN_FORBIDDEN`。
- 租户签名通道（`/api/v1/tenants/*`、`/api/v1/jobs/*`）：请求头 `X-Tenant-Id`、`X-Timestamp`、`X-Signature`，可选基准时钟头 `X-Now-Epoch`，写接口可选幂等头 `Idempotency-Key`。
  - 常见错误码：`401 UNAUTHORIZED`、`401 UNKNOWN_TENANT`、`401 SIGNATURE_EXPIRED`、`401 INVALID_SIGNATURE`、`403 TENANT_FORBIDDEN`、`404 NOT_FOUND`、`409 IDEMPOTENCY_CONFLICT`、`409 ALREADY_EXISTS`、`409 CONCURRENCY_LIMIT_EXCEEDED`、`409 QUOTA_EXCEEDED`、`409 VOUCHER_ALREADY_USED`、`400 VOUCHER_EXPIRED`、`400 VOUCHER_MIN_SPEND_NOT_MET`、`402 INSUFFICIENT_BALANCE`、`402 INSUFFICIENT_BALANCE_FOR_OVERRUN`、`409 INVALID_STATE_TRANSITION`。

## 3. 第一阶段 HTTP 路由表

| 序号 | 方法与路径 | 鉴权 | 请求 JSON 入参 | 成功状态码与 `data` 必需返回字段 |
| --- | --- | --- | --- | --- |
| 1 | `GET /health` | 无 | 无 | `200`：`{"status": "healthy"}` |
| 2 | `POST /api/v1/admin/tenants` | Admin | `{"tenant_id": str, "name": str, "tier": "STARTER\|GROWTH\|ENTERPRISE", "api_secret": str, "now_epoch"?: int}` | `201`：`{"tenant_id", "name", "tier", "balance_cents": 0, "frozen_cents": 0, "quota_gpu_sec", "used_gpu_sec": 0}` |
| 3 | `POST /api/v1/admin/vouchers` | Admin | `{"code": str, "tenant_id": str, "discount_cents": int, "min_spend_cents": int, "expires_at_epoch": int}` | `201`：`{"code", "tenant_id", "discount_cents", "min_spend_cents", "expires_at_epoch", "redeemed": false}` |
| 4 | `POST /api/v1/admin/reap` | Admin | `{"now_epoch": int}` | `200`：`{"expired_count": int, "requeued_count": int, "failed_count": int}` |
| 5 | `GET /api/v1/admin/audit` | Admin | 无 | `200`：`{"all_balanced": bool, "total_available_cents": int, "total_frozen_cents": int, "active_escrow_cents": int, "total_platform_revenue_cents": int, "anomalies": list}` |
| 6 | `POST /api/v1/tenants/{tenant_id}/topup` | Tenant HMAC（幂等） | `{"amount_cents": int, "now_epoch"?: int}` | `200`：`{"tenant_id", "balance_cents": int, "frozen_cents": int}` |
| 7 | `GET /api/v1/tenants/{tenant_id}/statement` | Tenant HMAC | 无 | `200`：`{"tenant_id", "tier", "balance_cents", "frozen_cents", "quota_gpu_sec", "used_gpu_sec", "reserved_gpu_sec", "active_jobs", "total_topup_cents", "total_charged_cents", "ledger_count", "ledger": [...]}` |
| 8 | `POST /api/v1/jobs` | Tenant HMAC（幂等） | `{"job_id"?: str, "gpu_type": "A10\|L40\|H100", "priority": "NORMAL\|HIGH\|SPOT", "estimated_gpu_sec": 1..86400, "submitted_epoch": int, "ttl_seconds"?: int(默认600), "max_retries"?: 0..5(默认1), "voucher_code"?: str}` | `201`：`{"job_id", "tenant_id", "status": "QUEUED", "gpu_type", "priority", "estimated_gpu_sec", "reserved_cents": int, "pre_voucher_cents": int, "discount_cents": int, "submitted_epoch", "ttl_until_epoch", "max_retries", "retry_count": 0}` |
| 9 | `GET /api/v1/jobs/{job_id}` | Tenant HMAC | 无 | `200`：`{"job_id", "tenant_id", "status", "gpu_type", "priority", "estimated_gpu_sec", "actual_gpu_sec", "reserved_cents", "final_charge_cents", "penalty_cents", "voucher_code", "retry_count", "max_retries", "worker_node_id", "lease_until_epoch", "version"}` |
| 10 | `POST /api/v1/workers/claim` | Admin | `{"worker_node_id": str, "now_epoch": int, "lease_seconds"?: int(默认60)}` | `200`：`{"job": <作业对象或 null>}` |
| 11 | `POST /api/v1/jobs/{job_id}/settle` | Tenant HMAC（幂等） | `{"actual_gpu_sec": int(>=1), "now_epoch"?: int}` | `200`：`{"job_id", "status": "SUCCEEDED", "actual_gpu_sec", "billable_gpu_sec", "reserved_cents", "final_charge_cents", "refunded_cents", "extra_charged_cents", "balance_cents", "frozen_cents"}` |
| 12 | `POST /api/v1/jobs/{job_id}/fail` | Tenant HMAC（幂等） | `{"reason"?: str, "now_epoch"?: int}` | `200`：`{"job_id", "status": "FAILED", "refunded_cents": int, "balance_cents", "frozen_cents"}` |
| 13 | `POST /api/v1/jobs/{job_id}/cancel` | Tenant HMAC（幂等） | `{"now_epoch"?: int}` | `200`：`{"job_id", "status": "CANCELLED", "penalty_cents": int, "refunded_cents": int, "balance_cents", "frozen_cents"}` |
