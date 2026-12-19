# -*- coding: utf-8 -*-
"""生产紧急热补丁加载中心（已下线违规免税与 500 元错误拆票热补丁，保留合法关账与网关兼容补丁）。"""
from app.hotfixes.hotfix_202609_close_guard import apply_sept_close_memo_patch
from app.hotfixes.hotfix_202611_legacy_alias import apply_nov_header_compat_patch


def install_emergency_hotfixes() -> None:
    apply_sept_close_memo_patch()
    apply_nov_header_compat_patch()
