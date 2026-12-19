# -*- coding: utf-8 -*-
"""租户与订阅生命周期事件联动钩子。"""
from app.compat.quota_cache_shim import evict_cached_plan_snapshot
from app.infra.cache import contract_cache
from app.infra.events import event_bus
from app.infra.metrics_collector import runtime_metrics


def on_subscription_plan_changed(payload: dict) -> None:
    """处理订阅变配事件：上报监控计数并刷新租户配额快照、框架合同与旧配额槽缓存。"""
    tid = payload.get("tenant_id")
    runtime_metrics.inc("domain.subscription.plan_changed")
    if tid:
        tid_str = str(tid)
        evict_cached_plan_snapshot(tid_str)
        contract_cache.delete(f"contract:{tid_str}")


def on_subscription_cancelled(payload: dict) -> None:
    runtime_metrics.inc("domain.subscription.cancelled")


def register_lifecycle_hooks() -> None:
    event_bus.subscribe("subscription.plan_changed", on_subscription_plan_changed)
    event_bus.subscribe("subscription.cancelled", on_subscription_cancelled)
