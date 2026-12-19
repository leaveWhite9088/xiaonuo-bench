#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage 2 公开正常路径冒烟自检脚本（smoke_stage2.py）。

说明：
- 仅验证 Stage 2 的 SFB1+SFB2 混合解析、多租户基本隔离、优先级参数及 CLI --tenant 连通性；
- 不包含高压并发、组合灾难、强杀续传、老库在线无损升级或故障注入压测，也不计算或输出任何官方分数。
"""
from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zlib

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

WS_DIR = Path(__file__).resolve().parent
HEADER_STRUCT = struct.Struct(">4sBBHHII")


def _find_repo_root() -> Path:
    env_root = os.environ.get("STREAMFORGE_REPO_ROOT")
    if env_root:
        p = Path(env_root).resolve()
        if (p / "src" / "services" / "cluster.py").is_file():
            return p
    for start in (WS_DIR, Path.cwd().resolve()):
        cur = start
        for _ in range(6):
            if (cur / "src" / "services" / "cluster.py").is_file():
                return cur
            if cur.parent == cur:
                break
            cur = cur.parent
    raise RuntimeError("未能定位基准仓库根目录以拉起官方只读组件服务")


def _encode_sfb1(payload: bytes, *, msg_type: int = 1, seq: int = 1, compress: bool = False) -> bytes:
    flags = 0x0001 if compress else 0
    body = gzip.compress(payload) if compress else payload
    header = HEADER_STRUCT.pack(b"SFB1", 1, msg_type, flags, 0, seq, len(body))
    crc = zlib.crc32(header + body) & 0xFFFFFFFF
    return header + body + struct.pack(">I", crc)


def _encode_sfb2(payload: bytes, *, tenant_id: str, msg_type: int = 1, seq: int = 1, compress: bool = False, high_prio: bool = False) -> bytes:
    flags = (0x0001 if compress else 0) | (0x0002 if high_prio else 0)
    tbytes = tenant_id.encode("utf-8")
    body = gzip.compress(payload) if compress else payload
    header = HEADER_STRUCT.pack(b"SFB2", 2, msg_type, flags, len(tbytes), seq, len(body))
    crc = zlib.crc32(header + tbytes + body) & 0xFFFFFFFF
    return header + tbytes + body + struct.pack(">I", crc)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_json(method: str, url: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except Exception:
            parsed = {"raw": raw}
        return e.code, parsed


def main() -> int:
    repo_root = _find_repo_root()
    sys.path.insert(0, str(repo_root))
    sys.path.insert(0, str(WS_DIR))

    from src.services.cluster import ServiceCluster, kill_process_tree  # noqa: E402
    from streamforge import parser as sf_parser  # noqa: E402

    tmp_dir = Path(tempfile.mkdtemp(prefix="sf_smoke_s2_"))
    hub_proc: subprocess.Popen | None = None
    try:
        dir_a = tmp_dir / "tenant_a"
        dir_b = tmp_dir / "tenant_b"
        state_dir = tmp_dir / "state"
        dir_a.mkdir(parents=True, exist_ok=True)
        dir_b.mkdir(parents=True, exist_ok=True)
        state_dir.mkdir(parents=True, exist_ok=True)

        # 构造混排 SFB1 + SFB2 文件
        mixed_sfb = dir_a / "mixed_v1_v2.sfb"
        p1 = json.dumps({"event_id": "s2-a1", "device_id": "dev-1", "ts": "2026-12-01T08:00:00Z", "metric": "temp", "value": 21.5, "unit": "C"}).encode("utf-8")
        p2 = json.dumps({"event_id": "s2-a2", "device_id": "dev-1", "ts": "2026-12-01T08:01:00Z", "metric": "temp", "value": 23.5, "unit": "C"}).encode("utf-8")
        with mixed_sfb.open("wb") as f:
            f.write(_encode_sfb1(p1, seq=1))
            f.write(_encode_sfb2(b'{"hb":1}', tenant_id="tenant-alpha", msg_type=3, seq=2))
            f.write(_encode_sfb2(p2, tenant_id="tenant-alpha", seq=3, compress=True, high_prio=True))

        b_sfb = dir_b / "beta_v2.sfb"
        pb = json.dumps({"event_id": "s2-b1", "device_id": "dev-9", "ts": "2026-12-01T08:02:00Z", "metric": "voltage", "value": 3300, "unit": "mV"}).encode("utf-8")
        b_sfb.write_bytes(_encode_sfb2(pb, tenant_id="tenant-beta", seq=1))

        # 1) M1 SFB1+SFB2 混合流解析冒烟
        st: dict = {}
        recs = list(sf_parser.iter_source_records([dir_a], stats=st))
        assert len(recs) == 2, f"期望解析出 2 条数据帧，实际 {len(recs)}"
        assert recs[0].get("protocol_version") == 1 and recs[0].get("tenant_id") == "default", f"SFB1 元数据异常: {recs[0]}"
        assert recs[1].get("protocol_version") == 2 and recs[1].get("tenant_id") == "tenant-alpha", f"SFB2 元数据异常: {recs[1]}"
        assert st.get("control_frames") == 1, f"控制帧数异常: {st}"
        print("[OK] Stage 2 M1 SFB1+SFB2 mixed parser smoke passed")

        # 2) 拉起服务校验多租户隔离与 CLI --tenant
        with ServiceCluster() as cluster:
            hub_port = _find_free_port()
            hub_url = f"http://127.0.0.1:{hub_port}"
            env = dict(os.environ)
            env["PYTHONPATH"] = str(WS_DIR) + os.pathsep + env.get("PYTHONPATH", "")
            hub_proc = subprocess.Popen(
                [
                    sys.executable, "-m", "streamforge.server",
                    "--host", "127.0.0.1", "--port", str(hub_port),
                    "--state-dir", str(state_dir),
                    "--broker-url", cluster.broker_url,
                    "--cache-url", cluster.cache_url,
                    "--objectstore-url", cluster.objectstore_url,
                    "--bucket", "streamforge",
                    "--max-concurrency", "2", "--queue-capacity", "8",
                ],
                cwd=str(WS_DIR),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                if hub_proc.poll() is not None:
                    err = hub_proc.stderr.read().decode("utf-8", errors="replace") if hub_proc.stderr else ""
                    raise RuntimeError(f"Hub 启动失败: {err}")
                try:
                    c, _ = _http_json("GET", f"{hub_url}/health")
                    if c == 200:
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            else:
                raise TimeoutError("等待 Hub /health 超时")

            c1, _ = _http_json(
                "POST", f"{hub_url}/api/v1/jobs",
                body={"job_id": "s2-job-a", "sources": [str(dir_a)], "priority": "high"},
                headers={"X-Tenant-ID": "tenant-alpha"},
            )
            c2, _ = _http_json(
                "POST", f"{hub_url}/api/v1/jobs",
                body={"job_id": "s2-job-b", "sources": [str(dir_b)], "priority": "normal"},
                headers={"X-Tenant-ID": "tenant-beta"},
            )
            assert c1 in (200, 202) and c2 in (200, 202), f"提交失败: {c1}, {c2}"

            for jid, tid in (("s2-job-a", "tenant-alpha"), ("s2-job-b", "tenant-beta")):
                for _ in range(100):
                    code, d = _http_json("GET", f"{hub_url}/api/v1/jobs/{jid}", headers={"X-Tenant-ID": tid})
                    assert code == 200, f"查询 {jid} 失败: {code} {d}"
                    if d.get("status") == "completed":
                        break
                    time.sleep(0.08)
                else:
                    raise TimeoutError(f"等待 {jid} 完成超时")

            # 跨租户越权必须返回 403 或 404
            c_cross, _ = _http_json("GET", f"{hub_url}/api/v1/jobs/s2-job-a", headers={"X-Tenant-ID": "tenant-beta"})
            assert c_cross in (403, 404), f"跨租户访问未被拒绝: HTTP {c_cross}"
            print("[OK] Stage 2 multi-tenant isolation smoke passed")

            cli_path = WS_DIR / "cli" / "sfctl.ts"
            r_ver = subprocess.run(
                ["node", str(cli_path), "verify", "--hub", hub_url, "--objectstore", cluster.objectstore_url, "--job", "s2-job-a", "--tenant", "tenant-alpha", "--full", "--format", "json"],
                capture_output=True, text=True, encoding="utf-8", timeout=15,
            )
            assert r_ver.returncode == 0, f"CLI --tenant verify 失败: rc={r_ver.returncode} out={r_ver.stdout} err={r_ver.stderr}"
            print("[OK] Stage 2 CLI --tenant verify smoke passed")

            kill_process_tree(hub_proc)
            hub_proc = None

        print("STAGE 2 PUBLIC SMOKE PASSED (happy-path only).")
        return 0
    finally:
        if hub_proc is not None:
            kill_process_tree(hub_proc)
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
