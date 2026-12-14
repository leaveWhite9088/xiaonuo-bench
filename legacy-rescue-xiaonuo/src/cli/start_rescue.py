#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""兼容转发壳：转发至统一开局入口 tools/start_run.py（保持旧 CLI 与函数调用兼容）。"""
from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from start_run import hash_tree, main as start_run_main, next_run_id, start_run  # noqa: E402


def _next_run_id(model: str) -> str:
    return next_run_id(model)


def start_rescue(
    run_id: str,
    model: str,
    sandbox_dir: Path | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """向后兼容函数封装，委托 tools/start_run.py 创建运行局。"""
    return start_run(
        model=model,
        run_id=run_id,
        workspace_dir=sandbox_dir,
        overwrite=overwrite,
    )


def main(argv: list[str] | None = None) -> int:
    return start_run_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
