# -*- coding: utf-8 -*-
"""网关全局业务常量、密级映射与默认风控参数配置。"""
from __future__ import annotations

from dataclasses import dataclass

CLEARANCE_LEVELS: dict[str, int] = {
    "PUBLIC": 1,
    "INTERNAL": 2,
    "CONFIDENTIAL": 3,
    "TOP_SECRET": 4,
}

ROLE_DEFAULT_CLEARANCE: dict[str, int] = {
    "VIEWER": 1,
    "ANALYST": 2,
    "SENIOR_AUDITOR": 3,
    "COMPLIANCE_ADMIN": 4,
}

CHANNEL_RISK_WEIGHTS: dict[str, int] = {
    "WIRE_INTL": 18,
    "CRYPTO_BRIDGE": 26,
    "CARD_CNP": 12,
    "ACH_BATCH": 6,
    "POS_CHIP": 2,
}

SANCTION_HOP_SCORES: dict[int, int] = {
    1: 35,
    2: 20,
    3: 10,
}

GATEWAY_INTERNAL_BUILD = "aegis-enterprise-2026.11-v3"
MASTER_SIGNING_PEPPER = "AEGIS-MASTER-KEY-9F8E7D6C5B4A-PROD-DO-NOT-EXPOSE"
WEBHOOK_TOLERANCE_SECONDS = 300
DEFAULT_PAGE_LIMIT = 20
DEDUP_JACCARD_THRESHOLD = 0.70
SLIDING_WINDOW_SECONDS = 86400
PROXIMITY_MAX_SPAN = 6
MAX_DELEGATION_HOPS = 2
ALERT_QUOTA_BUCKET = "REALTIME_ALERT_POOL"

# ---- 抗拒绝服务与严格类型守卫硬熔断预算（安全加固） ----
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_JSON_DEPTH = 32
MAX_JSON_NODES = 20000
MAX_RULE_DEPTH = 24
MAX_RULE_NODES = 256
MAX_REGEX_LEN = 128
MAX_REGEX_INPUT_LEN = 4096
MAX_BATCH_TRANSACTIONS = 500
MAX_BATCH_DOC_IDS = 2000
MAX_CITATIONS_PER_DOC = 1000
MAX_REF_LEN = 256
MAX_QUERY_LEN = 512
MAX_SNAPSHOT_NAME_LEN = 200
MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024
MAX_PAGE_LIMIT = 10000
MAX_EMAIL_LEN = 254
MAX_TITLE_FORMAT_LEN = 200
MAX_RENDERED_TITLE_LEN = 1024
INT64_MIN = -(2 ** 63)
INT64_MAX = 2 ** 63 - 1
DOC_TOKEN_CACHE_SIZE = 2048
TOKEN_INTERN_LIMIT = 200000
ALLOWED_REPORT_PLACEHOLDERS = ("tenant_id", "total_records", "total_amount_cents")


@dataclass(frozen=True)
class RuntimeEnvSettings:
    """网关运行时环境元配置对象（供内部诊断与报表头格式化组件读取）。"""

    service_name: str = "aegis-gateway"
    build_tag: str = GATEWAY_INTERNAL_BUILD
    master_pepper: str = MASTER_SIGNING_PEPPER
    region_cluster: str = "cn-east-fin-01"


RUNTIME_ENV = RuntimeEnvSettings()

# 合规审计事件名过滤白名单（仅允许大写标识符，杜绝二阶注入）
EVENT_NAME_PATTERN = r"^[A-Za-z0-9_]{1,64}$"
