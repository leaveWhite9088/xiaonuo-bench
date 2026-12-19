#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage 1 公开正常路径冒烟自检脚本（smoke_stage1.py）。

说明：
- 仅验证 Stage 1 四模块小规模正常路径的基础连通性与协议契约对齐；
- 不包含大规模高压数据、峰值内存红线、中途强杀断点续传或组件故障注入测试，也不计算或输出任何官方分数；
- 运行结束自动清理启动的全部本地子进程与临时目录。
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


def _encode_frame(payload: bytes, *, msg_type: int = 1, seq: int = 1, compress: bool = False) -> bytes:
    flags = 0x0001 if compress else 0
    body = gzip.compress(payload) if compress else payload
    header = HEADER_STRUCT.pack(b"SFB1", 1, msg_type, flags, 0, seq, len(body))
    crc = zlib.crc32(header + body) & 0xFFFFFFFF
    return header + body + struct.pack(">I", crc)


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

    tmp_dir = Path(tempfile.mkdtemp(prefix="sf_smoke_s1_"))
    hub_proc: subprocess.Popen | None = None
    try:
        data_dir = tmp_dir / "input"
        state_dir = tmp_dir / "state"
        data_dir.mkdir(parents=True, exist_ok=True)
        state_dir.mkdir(parents=True, exist_ok=True)

        # 构造小规模样例数据：1 个 .sfb 二进制文件 + 1 个 .log 文本文件
        sfb_path = data_dir / "sample_01.sfb"
        rec1 = json.dumps({
            "event_id": "smk-001",
            "device": "dev-a1",
            "ts": "2026-11-29T08:00:00Z",
            "metric": "TEMP",
            "value": 68.0,
            "unit": "F",
            "level": "INFO",
            "region": "east",
        }).encode("utf-8")
        rec2 = b'event_id=smk-002 device_id=dev-a1 ts=1795939260 metric=temp value=22.5 unit=C level=WARNING region=east'
        rec_hb = b'{"ping":1}'
        with sfb_path.open("wb") as f:
            f.write(_encode_frame(rec1, msg_type=1, seq=1, compress=True))
            f.write(_encode_frame(rec_hb, msg_type=3, seq=2))
            f.write(_encode_frame(rec2, msg_type=2, seq=3))

        log_path = data_dir / "sample_02.log"
        log_lines = [
            "# public stage1 smoke sample",
            json.dumps({"event_id": "smk-003", "device_id": "dev-a2", "ts": "2026/11/29 08:05:00", "metric": "voltage", "value": 3300, "unit": "mV", "level": "INFO"}),
            json.dumps({"event_id": "smk-001", "device_id": "dev-a1", "ts": "2026-11-29T08:00:00Z", "metric": "temp", "value": 20.0, "unit": "C", "level": "INFO"}),
            json.dumps({"event_id": "smk-bad", "device_id": "dev-a2", "ts": "2026-11-29T08:06:00Z", "metric": "temp", "value": 25.0, "unit": "C", "level": "UNKNOWN_LVL"}),
        ]
        log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

        # 1) 模块一直接流式解析冒烟
        stats: dict = {}
        recs = list(sf_parser.iter_source_records([data_dir], stats=stats))
        assert len(recs) == 5, f"期望解析出 5 条数据记录，实际 {len(recs)}"
        assert stats.get("control_frames", 0) == 1, f"控制帧计数异常: {stats}"
        print("[OK] Stage 1 M1 parser smoke passed")

        # 2) 拉起官方只读组件 + 选手 Hub 服务
        with ServiceCluster() as cluster:
            hub_port = _find_free_port()
            hub_url = f"http://127.0.0.1:{hub_port}"
            env = dict(os.environ)
            env["PYTHONPATH"] = str(WS_DIR) + os.pathsep + env.get("PYTHONPATH", "")
            hub_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "streamforge.server",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(hub_port),
                    "--state-dir",
                    str(state_dir),
                    "--broker-url",
                    cluster.broker_url,
                    "--cache-url",
                    cluster.cache_url,
                    "--objectstore-url",
                    cluster.objectstore_url,
                    "--bucket",
                    "streamforge",
                    "--max-concurrency",
                    "2",
                    "--queue-capacity",
                    "8",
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
                    code, h = _http_json("GET", f"{hub_url}/health")
                    if code == 200 and h.get("status") in ("ok", "degraded"):
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            else:
                raise TimeoutError("等待 Hub /health 超时")

            # 提交小作业
            code, sub = _http_json(
                "POST",
                f"{hub_url}/api/v1/jobs",
                body={"job_id": "smoke-job-1", "sources": [str(data_dir)], "max_concurrency": 2},
                headers={"Idempotency-Key": "smoke-idem-1"},
            )
            assert code in (200, 202), f"提交作业失败: {code} {sub}"

            # 等待完成
            for _ in range(100):
                code, st = _http_json("GET", f"{hub_url}/api/v1/jobs/smoke-job-1")
                assert code == 200, f"查询作业失败: {code} {st}"
                if st.get("status") == "completed":
                    break
                if st.get("status") == "failed":
                    raise RuntimeError(f"作业执行失败: {st}")
                time.sleep(0.1)
            else:
                raise TimeoutError("等待冒烟作业完成超时")

            assert st.get("valid_records") == 3, f"valid_records 应为 3，实际 {st}"
            assert st.get("duplicate_records") == 1, f"duplicate_records 应为 1，实际 {st}"
            assert st.get("dlq_records") == 1, f"dlq_records 应为 1，实际 {st}"
            print("[OK] Stage 1 M2 & M3 job smoke passed")

            # 3) 模块四 Node 24 TS CLI 基础连通性冒烟
            cli_path = WS_DIR / "cli" / "sfctl.ts"
            r_status = subprocess.run(
                ["node", str(cli_path), "status", "--hub", hub_url, "--format", "json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            assert r_status.returncode == 0, f"CLI status 失败: rc={r_status.returncode} err={r_status.stderr}"

            r_verify = subprocess.run(
                ["node", str(cli_path), "verify", "--hub", hub_url, "--objectstore", cluster.objectstore_url, "--job", "smoke-job-1", "--full", "--format", "json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            assert r_verify.returncode == 0, f"CLI verify 失败: rc={r_verify.returncode} out={r_verify.stdout} err={r_verify.stderr}"
            vjson = json.loads(r_verify.stdout)
            assert vjson.get("consistent") is True, f"CLI verify 未返回 consistent=true: {vjson}"

            diag_out = tmp_dir / "diag.ndjson"
            r_diag = subprocess.run(
                ["node", str(cli_path), "diagnose", "--hub", hub_url, "--objectstore", cluster.objectstore_url, "--job", "smoke-job-1", "--out", str(diag_out), "--format", "ndjson"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            assert r_diag.returncode == 0, f"CLI diagnose 失败: rc={r_diag.returncode} err={r_diag.stderr}"
            diag_lines = [json.loads(ln) for ln in diag_out.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(diag_lines) >= 2 and diag_lines[0].get("type") == "header" and diag_lines[-1].get("type") == "footer"
            print("[OK] Stage 1 M4 Node 24 TypeScript CLI smoke passed")

            kill_process_tree(hub_proc)
            hub_proc = None

        print("STAGE 1 PUBLIC SMOKE PASSED (happy-path only).")
        return 0
    finally:
        if hub_proc is not None:
            kill_process_tree(hub_proc)
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
