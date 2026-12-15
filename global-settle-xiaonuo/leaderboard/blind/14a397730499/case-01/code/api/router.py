# -*- coding: utf-8 -*-
"""路由表：把「方法 + 路径」映射到接口适配函数，并声明该接口是否以写事务执行。

适配函数签名统一为 ``(app, conn, path_params, query, payload) -> (status, body)``：
conn 由 app.py 按路由的 write 标记在对应事务里打开后传入，适配函数自己不管理事务。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import unquote

Handler = Callable[[Any, Any, "dict[str, str]", "dict[str, str]", "dict | None"], "tuple[int, dict]"]


@dataclass(frozen=True)
class Route:
    handler: Handler
    write: bool
    pattern: re.Pattern[str] | None = None      # 带路径参数的路由用命名分组正则


class Router:
    def __init__(self) -> None:
        self._static: dict[tuple[str, str], Route] = {}
        self._dynamic: dict[str, list[Route]] = {}

    def add(self, method: str, path_or_pattern: str, handler: Handler, *, write: bool) -> None:
        if "(?P<" in path_or_pattern:
            self._dynamic.setdefault(method, []).append(Route(handler, write, re.compile(path_or_pattern)))
        else:
            self._static[(method, path_or_pattern)] = Route(handler, write)

    def get(self, path_or_pattern: str, handler: Handler) -> None:
        self.add("GET", path_or_pattern, handler, write=False)

    def post(self, path_or_pattern: str, handler: Handler) -> None:
        self.add("POST", path_or_pattern, handler, write=True)

    def lookup(self, method: str, path: str) -> tuple[Handler, dict[str, str], bool] | None:
        route = self._static.get((method, path))
        if route is not None:
            return route.handler, {}, route.write
        for route in self._dynamic.get(method, ()):
            match = route.pattern.match(path) if route.pattern is not None else None
            if match is not None:
                params = {name: unquote(value) for name, value in match.groupdict().items()}
                return route.handler, params, route.write
        return None
