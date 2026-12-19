# -*- coding: utf-8 -*-
"""运行参数（全部可由环境变量覆写，便于确定性测试）。"""
from __future__ import annotations

import os


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return default


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


class Settings:
    """每次读取环境变量，保证同一进程内动态覆写也能生效。"""

    @property
    def poll_max_flows(self) -> int:
        return _int_env("OMNISYNC_POLL_MAX_FLOWS", 200)

    @property
    def safety_lag_sec(self) -> int:
        return _int_env("OMNISYNC_SAFETY_LAG_SEC", 120)

    @property
    def swiftc_lookback_sec(self) -> int:
        return _int_env("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800)

    @property
    def cloudx_lookback_sec(self) -> int:
        return _int_env("OMNISYNC_CLOUDX_LOOKBACK_SEC", 1800)

    @property
    def riverb_lookback_sec(self) -> int:
        return _int_env("OMNISYNC_RIVERB_LOOKBACK_SEC", 1800)

    @property
    def mapping_removal_threshold(self) -> int:
        return _int_env("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", 20)

    @property
    def wl_daily_add_cap(self) -> int:
        return _int_env("OMNISYNC_WL_DAILY_ADD_CAP", 30)

    @property
    def wl_shrink_pct(self) -> float:
        return _float_env("OMNISYNC_WL_SHRINK_PCT", 0.05)

    @property
    def swiftc_chunk_sec(self) -> int:
        return max(60, _int_env("OMNISYNC_SWIFTC_CHUNK_SEC", 1800))

    @property
    def poll_max_pages(self) -> int:
        return max(1, _int_env("OMNISYNC_POLL_MAX_PAGES", 200))

    @property
    def swiftc_read_max_skus(self) -> int:
        return max(1, _int_env("OMNISYNC_SWIFTC_READ_MAX_SKUS", 40))

    @property
    def swiftc_read_max_chars(self) -> int:
        return max(1, _int_env("OMNISYNC_SWIFTC_READ_MAX_CHARS", 1000))

    @property
    def riverb_read_max_skus(self) -> int:
        return max(1, _int_env("OMNISYNC_RIVERB_READ_MAX_SKUS", 200))

    @property
    def reread_max_retry(self) -> int:
        return max(0, _int_env("OMNISYNC_REREAD_MAX_RETRY", 2))

    @property
    def page_size(self) -> int:
        return max(1, _int_env("OMNISYNC_PAGE_SIZE", 50))

    @property
    def write_batch_limit(self) -> int:
        return max(1, _int_env("OMNISYNC_WRITE_BATCH_LIMIT", 500))

    @property
    def gateway_timeout(self) -> float:
        return _float_env("OMNISYNC_GATEWAY_TIMEOUT", 15.0)


SETTINGS = Settings()
