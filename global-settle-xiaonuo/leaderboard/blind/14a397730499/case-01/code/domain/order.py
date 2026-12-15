# -*- coding: utf-8 -*-
"""订单入站报文的类型化解析（纯校验，无 IO）：create / complete / cancel。

订单事件与状态常量也集中在这里，服务层只引用、不各自定义字符串。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from core import money as m
from core import validate as v
from core.errors import bad_request

EVENT_CREATE = "CREATE"
EVENT_COMPLETE = "COMPLETE"
EVENT_CANCEL = "CANCEL"
TERMINAL_EVENTS = (EVENT_COMPLETE, EVENT_CANCEL)
RIVAL_EVENT = {EVENT_COMPLETE: EVENT_CANCEL, EVENT_CANCEL: EVENT_COMPLETE}

STATUS_CREATED = "CREATED"
STATUS_COMPLETED = "COMPLETED"
STATUS_CANCELLED = "CANCELLED"
STATUS_PENDING_CREATE = "PENDING_CREATE"      # 终态事件先于 create 到达、暂存待汇合
EVENT_STATUS = {EVENT_COMPLETE: STATUS_COMPLETED, EVENT_CANCEL: STATUS_CANCELLED}

STAGES = ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP")
FAULT_CUSTOMER = "CUSTOMER"
FAULT_MERCHANT = "MERCHANT"
FAULT_PLATFORM = "PLATFORM"
FAULT_PARTIES = (FAULT_CUSTOMER, FAULT_MERCHANT, FAULT_PLATFORM)

_DELIVERY_FIELDS = (
    "customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge",
)


@dataclass(frozen=True)
class LineRequest:
    line_id: str
    sku: str
    category: str | None
    unit_price: Decimal
    qty: Decimal


@dataclass(frozen=True)
class CreateRequest:
    event_id: str
    channel: str | None
    order_id: str
    country: str
    store_id: str
    rider_id: str | None
    order_currency: str
    lines: tuple[LineRequest, ...]
    tax_charged: Decimal | None
    coupons: tuple
    customer_delivery_fee: Decimal
    rider_base_fee: Decimal
    distance_surcharge: Decimal
    weather_surcharge: Decimal
    night_surcharge: Decimal
    customer_paid: Decimal
    fx_rate: Decimal | None
    ordered_at: dt.datetime
    recorded_at: dt.datetime


@dataclass(frozen=True)
class CompleteRequest:
    event_id: str
    rider_id: str | None
    occurred_at: dt.datetime           # completed_at
    recorded_at: dt.datetime


@dataclass(frozen=True)
class CancelRequest:
    event_id: str
    stage: str
    fault_party: str
    occurred_at: dt.datetime           # cancelled_at
    recorded_at: dt.datetime


def _payload_dict(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise bad_request("INVALID_REQUEST", "请求体必须是 JSON 对象")
    return payload


def _delivery_amount(delivery: dict, field: str) -> Decimal:
    value = delivery.get(field)
    return m.ZERO if value is None else m.parse_amount(value, f"delivery_pricing.{field}")


def parse_create_payload(payload: object) -> CreateRequest:
    payload = _payload_dict(payload)
    event_id = v.require_str(payload, "event_id")
    order_id = v.require_str(payload, "order_id")
    country = v.optional_code(payload, "country")
    store_id = v.require_str(payload, "store_id")
    rider_id = v.optional_str(payload, "rider_id")
    order_currency = v.optional_code(payload, "order_currency")

    raw_lines = v.optional_list(payload, "lines")
    if not raw_lines:
        raise bad_request("INVALID_REQUEST", "lines 不能为空")
    lines: list[LineRequest] = []
    seen_line_ids: set[str] = set()
    for index, item in enumerate(raw_lines):
        prefix = f"lines[{index}]"
        if not isinstance(item, dict):
            raise bad_request("INVALID_REQUEST", f"{prefix} 必须是 JSON 对象")
        line_id = v.require_str(item, "line_id", max_len=64)
        if line_id in seen_line_ids:
            raise bad_request("INVALID_REQUEST", f"{prefix}.line_id 重复: {line_id}")
        seen_line_ids.add(line_id)
        lines.append(LineRequest(
            line_id=line_id,
            sku=v.optional_str(item, "sku", max_len=64) or "",
            category=v.optional_str(item, "category", max_len=64),
            unit_price=m.parse_amount(item.get("unit_price"), f"{prefix}.unit_price"),
            qty=m.parse_positive(item.get("qty"), f"{prefix}.qty"),
        ))

    tax_charged_raw = payload.get("tax_charged")
    tax_charged = None if tax_charged_raw is None else m.parse_amount(tax_charged_raw, "tax_charged")

    delivery = v.optional_dict(payload, "delivery_pricing")
    amounts = {field: _delivery_amount(delivery, field) for field in _DELIVERY_FIELDS}

    fx_raw = payload.get("fx_rate")
    ordered_at = v.require_time(payload, "ordered_at")
    return CreateRequest(
        event_id=event_id,
        channel=v.optional_str(payload, "channel", max_len=32),
        order_id=order_id,
        country=country,
        store_id=store_id,
        rider_id=rider_id,
        order_currency=order_currency,
        lines=tuple(lines),
        tax_charged=tax_charged,
        coupons=tuple(v.optional_list(payload, "coupons")),
        customer_paid=m.parse_amount(payload.get("customer_paid"), "customer_paid"),
        fx_rate=None if fx_raw is None else m.parse_positive(fx_raw, "fx_rate"),
        ordered_at=ordered_at,
        recorded_at=v.optional_time(payload, "recorded_at") or ordered_at,
        **amounts,
    )


def parse_complete_payload(payload: object) -> CompleteRequest:
    payload = _payload_dict(payload)
    occurred_at = v.require_time(payload, "completed_at")
    return CompleteRequest(
        event_id=v.require_str(payload, "event_id"),
        rider_id=v.optional_str(payload, "rider_id"),
        occurred_at=occurred_at,
        recorded_at=v.optional_time(payload, "recorded_at") or occurred_at,
    )


def parse_cancel_payload(payload: object) -> CancelRequest:
    payload = _payload_dict(payload)
    occurred_at = v.require_time(payload, "cancelled_at")
    return CancelRequest(
        event_id=v.require_str(payload, "event_id"),
        stage=v.require_enum(payload, "stage", STAGES),
        fault_party=v.require_enum(payload, "fault_party", FAULT_PARTIES),
        occurred_at=occurred_at,
        recorded_at=v.optional_time(payload, "recorded_at") or occurred_at,
    )
