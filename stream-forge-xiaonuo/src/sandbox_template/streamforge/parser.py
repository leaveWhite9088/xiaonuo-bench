# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（初始骨架，请按 CONTRACT.md 从零实现）。"""
from __future__ import annotations

from pathlib import Path
from typing import BinaryIO, Iterator


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    raise NotImplementedError("请按 CONTRACT.md 第 1.1 & 1.3 节实现流式二进制帧解析")


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    raise NotImplementedError("请按 CONTRACT.md 第 1.2 & 1.3 节实现混合编码文本日志流式解析")


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    raise NotImplementedError("请按 CONTRACT.md 第 1.3 节实现多源统一流式摄取")
