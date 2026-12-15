#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双区匿名包封存区交付物去重压缩归档工具（xiaonuo-sealed-bundle-v1）。

核心能力：
- 内容寻址去重（相同内容仅存一份 blobs/<sha256>，多轮快照间零重复）；
- LZMA（tar.xz）高压缩比无损归档，保持 100% 自包含且确定性可复现；
- 严格防路径穿越与逐块 SHA-256 完整性校验，支持按需整包还原或单文件读取。
"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import re
import tarfile
from typing import Any

BUNDLE_FILENAME = "bundle.tar.xz"
BUNDLE_SCHEMA = "xiaonuo-sealed-bundle-v1"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def bundle_path_in(deliverables_dir: Path) -> Path:
    return Path(deliverables_dir) / BUNDLE_FILENAME


def has_bundle(deliverables_dir: Path) -> bool:
    return bundle_path_in(deliverables_dir).is_file()


def _validate_rel_posix(rel: str) -> Path:
    if not isinstance(rel, str) or not rel or "\\" in rel or rel.startswith("/"):
        raise ValueError(f"非法归档相对路径: {rel!r}")
    parts = rel.split("/")
    for seg in parts:
        if seg in ("", ".", "..") or ":" in seg:
            raise ValueError(f"非法归档路径分段: {rel!r}")
    return Path(*parts)


def _make_tar_info(name: str, size: int) -> tarfile.TarInfo:
    ti = tarfile.TarInfo(name=name)
    ti.size = size
    ti.mtime = 0
    ti.mode = 0o644
    ti.uid = 0
    ti.gid = 0
    ti.uname = ""
    ti.gname = ""
    return ti


def pack_directory_to_bundle(
    src_dir: Path,
    dst_bundle: Path,
    *,
    preset: int = 6,
) -> dict[str, int]:
    """将 src_dir 下所有文件去重并确定性压入 dst_bundle（tar.xz）。"""
    src_root = Path(src_dir).resolve()
    dst_path = Path(dst_bundle)
    dst_path.parent.mkdir(parents=True, exist_ok=True)

    entries: dict[str, str] = {}
    blobs: dict[str, bytes] = {}
    raw_bytes = 0
    non_empty_dirs: set[str] = set()

    for f in sorted((p for p in src_root.rglob("*") if p.is_file()), key=lambda x: x.relative_to(src_root).as_posix()):
        rel = f.relative_to(src_root).as_posix()
        _validate_rel_posix(rel)
        data = f.read_bytes()
        raw_bytes += len(data)
        digest = hashlib.sha256(data).hexdigest()
        entries[rel] = digest
        if digest not in blobs:
            blobs[digest] = data
        parent = f.parent
        while parent != src_root:
            non_empty_dirs.add(parent.relative_to(src_root).as_posix())
            parent = parent.parent

    empty_dirs: list[str] = []
    for d in sorted((p for p in src_root.rglob("*") if p.is_dir()), key=lambda x: x.relative_to(src_root).as_posix()):
        rel = d.relative_to(src_root).as_posix()
        if rel not in non_empty_dirs:
            _validate_rel_posix(rel)
            empty_dirs.append(rel)

    manifest: dict[str, Any] = {
        "schema": BUNDLE_SCHEMA,
        "file_count": len(entries),
        "unique_blobs": len(blobs),
        "raw_bytes": raw_bytes,
        "entries": entries,
    }
    if empty_dirs:
        manifest["empty_dirs"] = empty_dirs

    manifest_bytes = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")

    with tarfile.open(dst_path, mode="w:xz", preset=preset) as tf:
        tf.addfile(_make_tar_info("manifest.json", len(manifest_bytes)), io.BytesIO(manifest_bytes))
        for digest in sorted(blobs.keys()):
            payload = blobs[digest]
            tf.addfile(_make_tar_info(f"blobs/{digest}", len(payload)), io.BytesIO(payload))

    return {
        "file_count": len(entries),
        "unique_blobs": len(blobs),
        "raw_bytes": raw_bytes,
        "bundle_bytes": dst_path.stat().st_size,
    }


def _read_manifest_from_tar(tf: tarfile.TarFile) -> dict[str, Any]:
    try:
        member = tf.getmember("manifest.json")
    except KeyError as exc:
        raise ValueError("归档缺少 manifest.json") from exc
    fh = tf.extractfile(member)
    if fh is None:
        raise ValueError("归档 manifest.json 不可读")
    manifest = json.loads(fh.read().decode("utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema") != BUNDLE_SCHEMA:
        raise ValueError(f"不支持的归档 schema: {manifest.get('schema') if isinstance(manifest, dict) else type(manifest)}")
    entries = manifest.get("entries")
    if not isinstance(entries, dict):
        raise ValueError("归档 manifest.json 缺少合法 entries 映射")
    for rel, digest in entries.items():
        _validate_rel_posix(rel)
        if not isinstance(digest, str) or not _HEX64_RE.match(digest):
            raise ValueError(f"归档条目 {rel!r} 的 SHA-256 非法: {digest!r}")
    for ed in manifest.get("empty_dirs") or []:
        _validate_rel_posix(ed)
    return manifest


def load_bundle_manifest(bundle_path: Path) -> dict[str, Any]:
    with tarfile.open(Path(bundle_path), mode="r:xz") as tf:
        return _read_manifest_from_tar(tf)


def verify_bundle(bundle_path: Path) -> tuple[bool, str, dict[str, Any]]:
    """严格校验归档结构、路径安全性及全部 blob 的 SHA-256 完整性。"""
    p = Path(bundle_path)
    if not p.is_file():
        return False, f"归档文件不存在: {p}", {}
    try:
        with tarfile.open(p, mode="r:xz") as tf:
            manifest = _read_manifest_from_tar(tf)
            needed_digests = set(manifest["entries"].values())
            for digest in sorted(needed_digests):
                bname = f"blobs/{digest}"
                try:
                    m = tf.getmember(bname)
                except KeyError:
                    return False, f"归档缺失内容块 {bname}", {}
                fh = tf.extractfile(m)
                if fh is None:
                    return False, f"归档内容块不可读 {bname}", {}
                data = fh.read()
                actual = hashlib.sha256(data).hexdigest()
                if actual != digest:
                    return False, f"归档内容块 {bname} SHA-256 校验失败（实际 {actual[:12]}）", {}
            return True, "ok", manifest
    except Exception as exc:
        return False, f"归档解析或校验异常: {exc}", {}


def extract_bundle(
    bundle_path: Path,
    dst_dir: Path,
    *,
    prefix: str | None = None,
) -> dict[str, Any]:
    """将归档无损还原至 dst_dir（可选仅还原指定目录前缀），逐块核验 SHA-256。"""
    dst_root = Path(dst_dir).resolve()
    dst_root.mkdir(parents=True, exist_ok=True)
    norm_prefix = prefix.lstrip("/") if prefix else None

    with tarfile.open(Path(bundle_path), mode="r:xz") as tf:
        manifest = _read_manifest_from_tar(tf)
        entries: dict[str, str] = manifest["entries"]

        selected: list[tuple[str, str]] = []
        for rel, digest in sorted(entries.items()):
            if norm_prefix is not None and not rel.startswith(norm_prefix):
                continue
            selected.append((rel, digest))

        needed_digests = {digest for _, digest in selected}
        blob_cache: dict[str, bytes] = {}
        for digest in sorted(needed_digests):
            bname = f"blobs/{digest}"
            m = tf.getmember(bname)
            fh = tf.extractfile(m)
            if fh is None:
                raise ValueError(f"归档内容块不可读: {bname}")
            data = fh.read()
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"归档内容块 SHA-256 损坏: {bname}")
            blob_cache[digest] = data

        for ed in manifest.get("empty_dirs") or []:
            if norm_prefix is not None and not (ed + "/").startswith(norm_prefix):
                continue
            (dst_root / _validate_rel_posix(ed)).mkdir(parents=True, exist_ok=True)

        for rel, digest in selected:
            out_path = dst_root / _validate_rel_posix(rel)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(blob_cache[digest])

    return manifest


def read_bundle_bytes(bundle_path: Path, rel_path: str) -> bytes:
    """直接读取归档内单个文件的原始字节并校验 SHA-256。"""
    norm_rel = rel_path.replace("\\", "/").lstrip("/")
    _validate_rel_posix(norm_rel)
    with tarfile.open(Path(bundle_path), mode="r:xz") as tf:
        manifest = _read_manifest_from_tar(tf)
        digest = manifest["entries"].get(norm_rel)
        if not digest:
            raise FileNotFoundError(f"归档中不存在条目: {norm_rel}")
        m = tf.getmember(f"blobs/{digest}")
        fh = tf.extractfile(m)
        if fh is None:
            raise ValueError(f"归档内容块不可读: blobs/{digest}")
        data = fh.read()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"归档内容块 SHA-256 损坏: blobs/{digest}")
        return data


def read_bundle_text(bundle_path: Path, rel_path: str, encoding: str = "utf-8") -> str:
    return read_bundle_bytes(bundle_path, rel_path).decode(encoding, errors="replace")
