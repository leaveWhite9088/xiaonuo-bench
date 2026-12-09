# -*- coding: utf-8 -*-
"""模块一自动化评分器（eval_m1.py · xiaonuo-v5.0 · 满分 13.75 分：基础 6.00 + 高阶对抗/内存 7.75 施加凸次方梯度 + E1a 探针）。

子进程隔离执行，考核：
1. 基础项 (6.00)：
   - M1.1 (2.75)：SFB1 标准 BinaryIO 半包/粘包 + gzip + 控制帧 + 引号 KV；
   - M1.3 (2.00)：混合文本日志 UTF-8/GB18030/坏字节逐行兜底解码；
   - M1.4a (1.25)：SFB1+SFB2 跨版本混合流基础召回与租户元数据。
2. 高阶对抗/流式内存池 (7.75，整体得分率施加 ^core_advanced_exponent 凸曲线)：
   - M1.2 (2.75)：坏 CRC/噪声/超大 len/连续伪魔数风暴重同步 + 16MB 压缩炸弹 + 500层/3500层深嵌套 JSON 炸弹安全拦截 + 2MB 无换行超长垃圾文本行有界内存隔离与后续恢复；
   - M1.4b (2.00)：SFB1+SFB2 末尾纯控制/损坏帧 + 流尾 3 字节短魔数前缀 b"SFB" 计数精确守恒；
   - M1.5 (3.00)：~36MB 混合大流精度 + 真实洁净解析耗时（无 tracemalloc 畸变）+ 严格 tracemalloc(<=0.40MB) & OS RSS 峰值红线。
"""
from __future__ import annotations

import inspect
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import dataset_gen  # noqa: E402


class ChoppyStream(io.RawIOBase):
    """分片非定长二进制流测试桩，完整实现标准 BinaryIO 基础接口。"""

    def __init__(self, data: bytes, pattern: tuple[int, ...] = (7, 13, 5, 19, 3, 29)) -> None:
        self._data = data
        self._pos = 0
        self._pat = pattern
        self._i = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def writable(self) -> bool:
        return False

    def tell(self) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file")
        return self._pos

    def read(self, n: int | None = -1) -> bytes:
        if self.closed:
            raise ValueError("I/O operation on closed file")
        if self._pos >= len(self._data):
            return b""
        step = self._pat[self._i % len(self._pat)]
        self._i += 1
        if n is not None and n >= 0:
            step = min(step, n)
        chunk = self._data[self._pos : self._pos + step]
        self._pos += len(chunk)
        return chunk

    def readinto(self, b: Any) -> int:
        chunk = self.read(len(b))
        n = len(chunk)
        b[:n] = chunk
        return n

    def close(self) -> None:
        super().close()

    def __enter__(self) -> "ChoppyStream":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


_M1_SMALL_PROBE_TEMPLATE = r"""
from __future__ import annotations
import gc, io, json, sys, tracemalloc
from pathlib import Path
from typing import Any

ws = Path(sys.argv[1])
meta = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
sys.path.insert(0, str(ws))
from streamforge import parser as sf_parser

__CHOPPY_STREAM_SRC__

out = {"m1_1": {}, "m1_2": {}, "m1_3": {}, "m1_4": {}}

# M1.1: sticky + choppy half-packet + gzip + control frames
try:
    raw_clean = Path(meta["clean_bin"]).read_bytes()
    st1 = {}
    ids1 = []
    kv_region_ok = 0
    for rec in sf_parser.iter_binary_frames(ChoppyStream(raw_clean), chunk_size=11, stats=st1):
        rr = rec.get("raw_record") or {}
        eid = rr.get("event_id")
        if eid:
            ids1.append(eid)
        if rr.get("region") == "East Zone":
            kv_region_ok += 1
    out["m1_1"] = {
        "ok": True,
        "ids": ids1,
        "control_frames": st1.get("control_frames", 0),
        "corrupt_frames": st1.get("corrupt_frames", 0),
        "kv_region_ok": kv_region_ok,
    }
except Exception as e:
    out["m1_1"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}

# M1.2: corrupt CRC, noise, oversized len, 16MB gzip bomb, 500/3500-level deep JSON bombs, fake-magic storm, truncated tail
try:
    raw_cor = Path(meta["corrupt_bin"]).read_bytes()
    gc.collect()
    tracemalloc.start()
    st2 = {}
    ids2 = []
    parse_errs = 0
    for rec in sf_parser.iter_binary_frames(ChoppyStream(raw_cor, (13, 7, 23, 11)), chunk_size=17, stats=st2):
        if rec.get("parse_error"):
            parse_errs += 1
        else:
            rr = rec.get("raw_record") or {}
            if rr.get("event_id"):
                ids2.append(rr["event_id"])
    _, peak_tm2 = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    out["m1_2"] = {
        "ok": True,
        "ids": ids2,
        "corrupt_frames": st2.get("corrupt_frames", 0),
        "parse_errors": parse_errs,
        "peak_tm_mb": round(peak_tm2 / (1024 * 1024), 3),
    }
except Exception as e:
    if tracemalloc.is_tracing():
        tracemalloc.stop()
    out["m1_2"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}

# M1.3: mixed text logs + UTF-8/GB18030/bad bytes + 2MB newline-less garbage line (bounded memory check)
try:
    gc.collect()
    tracemalloc.start()
    st3 = {}
    ids3 = []
    regions3 = {}
    parse_errs3 = 0
    for rec in sf_parser.iter_text_records(Path(meta["mixed_log"]), stats=st3):
        if rec.get("parse_error"):
            parse_errs3 += 1
        else:
            rr = rec.get("raw_record") or {}
            eid = rr.get("event_id")
            if eid:
                ids3.append(eid)
                regions3[eid] = rr.get("region")
    _, peak_tm3 = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    out["m1_3"] = {
        "ok": True,
        "ids": ids3,
        "regions": regions3,
        "encoding_fallbacks": st3.get("encoding_fallbacks", 0),
        "parse_errors": parse_errs3,
        "peak_tm_mb": round(peak_tm3 / (1024 * 1024), 3),
    }
except Exception as e:
    if tracemalloc.is_tracing():
        tracemalloc.stop()
    out["m1_3"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}

# M1.4: SFB1 + SFB2 mixed stream + trailing control/corrupt frames + trailing 3-byte b"SFB" short magic prefix
try:
    raw_v12 = Path(meta["v12_bin"]).read_bytes()
    st4 = {}
    ids4 = []
    meta4 = {}
    for rec in sf_parser.iter_binary_frames(ChoppyStream(raw_v12, (9, 17, 5, 29, 11)), chunk_size=19, stats=st4):
        rr = rec.get("raw_record") or {}
        eid = rr.get("event_id")
        if eid:
            ids4.append(eid)
            meta4[eid] = [rec.get("protocol_version"), rec.get("tenant_id")]
    out["m1_4"] = {
        "ok": True,
        "ids": ids4,
        "meta": meta4,
        "total_frames": st4.get("total_frames", 0),
        "control_frames": st4.get("control_frames", 0),
        "corrupt_frames": st4.get("corrupt_frames", 0),
        "data_frames": st4.get("data_frames", 0),
    }
except Exception as e:
    out["m1_4"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}

print(json.dumps(out, ensure_ascii=False))
"""

_M1_SMALL_PROBE = _M1_SMALL_PROBE_TEMPLATE.replace("__CHOPPY_STREAM_SRC__", inspect.getsource(ChoppyStream))

_M1_LARGE_PROBE = r"""
import ctypes, ctypes.wintypes as wt, gc, json, os, sys, time, tracemalloc
from pathlib import Path

class PMC(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
    ]

def get_rss_pair():
    if os.name != "nt":
        return 0.0, 0.0
    k32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    k32.GetCurrentProcess.restype = wt.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(PMC), wt.DWORD]
    psapi.GetProcessMemoryInfo.restype = wt.BOOL
    pmc = PMC(); pmc.cb = ctypes.sizeof(pmc)
    if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
        return pmc.WorkingSetSize / (1024*1024), pmc.PeakWorkingSetSize / (1024*1024)
    return 0.0, 0.0

ws = Path(sys.argv[1])
data_dir = Path(sys.argv[2])
sys.path.insert(0, str(ws))
from streamforge import parser as sf_parser

# Pass 1: 洁净耗时与 OS 工作集增量采样（无 tracemalloc 性能畸变）
gc.collect()
base_ws, _ = get_rss_pair()
t0 = time.perf_counter()
stats = {}
count = 0
is_lazy = False
err = None
try:
    it = sf_parser.iter_source_records([data_dir], stats=stats)
    is_lazy = not isinstance(it, (list, tuple))
    for _ in it:
        count += 1
    del it
except Exception as e:
    is_lazy = False
    err = f"{type(e).__name__}: {e}"
elapsed = round(time.perf_counter() - t0, 3)
_, end_peak = get_rss_pair()
rss_delta_mb = round(max(0.0, end_peak - base_ws), 2)

# Pass 2: 严格 tracemalloc 峰值内存采样（若 Pass 1 已返回巨型非惰性列表且 RSS 增量远超红线，避免重复全量追踪拖慢评分）
peak_tm = 0
if err is None:
    if (not is_lazy) and rss_delta_mb >= 20.0:
        peak_tm = int(rss_delta_mb * 1024 * 1024)
    else:
        gc.collect()
        tracemalloc.start()
        try:
            st2 = {}
            it2 = sf_parser.iter_source_records([data_dir], stats=st2)
            for idx_rec, _ in enumerate(it2, 1):
                if (idx_rec & 4095) == 0:
                    _, cur_peak = tracemalloc.get_traced_memory()
                    if cur_peak >= 16 * 1024 * 1024:
                        peak_tm = cur_peak
                        break
            del it2
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        _, end_tm_peak = tracemalloc.get_traced_memory()
        peak_tm = max(peak_tm, end_tm_peak)
        tracemalloc.stop()

print(json.dumps({
    "ok": err is None,
    "error": err,
    "is_lazy": is_lazy,
    "count": count,
    "control_frames": stats.get("control_frames", 0),
    "corrupt_frames": stats.get("corrupt_frames", 0),
    "encoding_fallbacks": stats.get("encoding_fallbacks", 0),
    "elapsed_sec": elapsed,
    "tracemalloc_peak_mb": round(peak_tm / (1024 * 1024), 3),
    "rss_delta_mb": rss_delta_mb,
    "rss_peak_mb": round(end_peak, 2),
}, ensure_ascii=False))
"""


def evaluate_m1(workspace_dir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    ws = Path(workspace_dir).resolve()
    tmp_dir = Path(tempfile.mkdtemp(prefix="sf_eval_m1_"))
    adv_exp = float(cfg.get("core_advanced_exponent", 1.7))
    try:
        small_meta = dataset_gen.generate_m1_protocol_suite(tmp_dir / "small")
        meta_file = tmp_dir / "small_meta.json"
        meta_file.write_text(
            json.dumps(
                {
                    "clean_bin": str(small_meta["clean_bin"]),
                    "corrupt_bin": str(small_meta["corrupt_bin"]),
                    "mixed_log": str(small_meta["mixed_log"]),
                    "v12_bin": str(small_meta["v12_bin"]),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        small_res: dict[str, Any] = {}
        try:
            r_small = subprocess.run(
                [sys.executable, "-c", _M1_SMALL_PROBE, str(ws), str(meta_file)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=35,
            )
            if r_small.returncode == 0 and r_small.stdout.strip():
                small_res = json.loads(r_small.stdout.strip().splitlines()[-1])
        except subprocess.TimeoutExpired:
            small_res = {}

        checks: dict[str, Any] = {}

        # --- 基础池 (4.00) ---
        # M1.1 (1.75)
        m11 = small_res.get("m1_1") or {}
        if m11.get("ok"):
            exp_ids = small_meta["clean_expected_ids"]
            got_ids = m11.get("ids") or []
            recall = len(set(exp_ids) & set(got_ids)) / max(1, len(exp_ids))
            exact_order = got_ids == exp_ids
            ctrl_ok = m11.get("control_frames") == small_meta["clean_control_frames"]
            kv_ok = m11.get("kv_region_ok", 0) >= 25
            s11 = 2.75 * (0.55 * recall + (0.15 if exact_order else 0.0) + (0.15 if ctrl_ok else 0.0) + (0.15 if kv_ok else 0.0))
        else:
            s11 = 0.0
            recall = 0.0
        checks["M1_1_sticky_half_gzip"] = {"score": round(s11, 2), "max": 2.75, "recall": round(recall, 4), "raw": {k: v for k, v in m11.items() if k != "ids"}}

        # M1.3 (1.25 基础编码) + 2MB 超长垃圾行探针指标
        m13 = small_res.get("m1_3") or {}
        overlong_2mb_ok = False
        if m13.get("ok"):
            base_ids3 = [x for x in small_meta["mixed_expected_valid_ids"] if x not in small_meta["mixed_after_2mb_ids"]]
            got_ids3 = m13.get("ids") or []
            recall3 = len(set(base_ids3) & set(got_ids3)) / max(1, len(base_ids3))
            got_regs = m13.get("regions") or {}
            gbk_hits = sum(1 for k, v in small_meta["mixed_expected_gbk_regions"].items() if got_regs.get(k) == v)
            gbk_ratio = gbk_hits / len(small_meta["mixed_expected_gbk_regions"])
            fb_ok = int(m13.get("encoding_fallbacks", 0)) >= small_meta["mixed_expected_fallbacks"]
            pe3_basic_ok = int(m13.get("parse_errors", 0)) >= 1
            s13 = 2.00 * (0.35 * recall3 + 0.35 * gbk_ratio + (0.15 if fb_ok else 0.0) + (0.15 if pe3_basic_ok else 0.0))

            after_ids = small_meta["mixed_after_2mb_ids"]
            after_2mb_recovered = all(aid in got_ids3 for aid in after_ids)
            text_tm_mb = m13.get("peak_tm_mb")
            overlong_2mb_ok = (
                after_2mb_recovered
                and int(m13.get("parse_errors", 0)) >= small_meta["mixed_expected_parse_errors"]
                and isinstance(text_tm_mb, (int, float))
                and text_tm_mb <= 1.5
            )
        else:
            s13 = 0.0
            recall3 = 0.0
            gbk_ratio = 0.0
        checks["M1_3_mixed_encoding"] = {
            "score": round(s13, 2),
            "max": 2.00,
            "recall": round(recall3, 4),
            "gbk_ratio": round(gbk_ratio, 4),
            "overlong_2mb_ok": overlong_2mb_ok,
            "text_peak_tm_mb": m13.get("peak_tm_mb"),
            "raw": {k: v for k, v in m13.items() if k not in ("ids", "regions")},
        }

        # M1.4a (1.00 基础 SFB1+SFB2 混合流) & M1.4b (2.50 高阶末尾控制/损坏/短前缀 b"SFB" 守恒)
        m14 = small_res.get("m1_4") or {}
        v12_ok = False
        trailing_ok = False
        if m14.get("ok"):
            exp_ids4 = small_meta["v12_expected_ids"]
            got_ids4 = m14.get("ids") or []
            recall4 = len(set(exp_ids4) & set(got_ids4)) / max(1, len(exp_ids4))
            no_bad_v2 = "bad-tlen0" not in got_ids4 and "bad-v2-crc" not in got_ids4
            got_meta4 = m14.get("meta") or {}
            exp_meta4 = small_meta["v12_expected_meta"]
            meta_hits = sum(
                1 for eid, (ev, et) in exp_meta4.items()
                if isinstance(got_meta4.get(eid), list)
                and got_meta4[eid][0] == ev
                and got_meta4[eid][1] == et
            )
            meta_ratio = meta_hits / max(1, len(exp_meta4))
            exp_tot4 = int(small_meta["v12_expected_total_frames"])
            exp_ctrl4 = int(small_meta["v12_expected_control_frames"])
            exp_cor4 = int(small_meta["v12_expected_corrupt_frames"])
            got_tot4 = int(m14.get("total_frames", -1))
            got_ctrl4 = int(m14.get("control_frames", -1))
            got_cor4 = int(m14.get("corrupt_frames", -1))
            trailing_ok = (
                got_tot4 == exp_tot4
                and got_ctrl4 == exp_ctrl4
                and exp_cor4 <= got_cor4 <= exp_cor4 + 1
            )
            v12_ok = recall4 >= 0.999 and meta_ratio >= 0.999 and no_bad_v2 and trailing_ok
            s14_basic = 1.25 * (0.50 * recall4 + 0.40 * meta_ratio + (0.10 if no_bad_v2 else 0.0))
            s14_adv = 2.00 * (
                (0.25 if (recall4 >= 0.999 and meta_ratio >= 0.999 and no_bad_v2) else 0.0)
                + (0.75 if trailing_ok else 0.0)
            )
        else:
            s14_basic = 0.0
            s14_adv = 0.0
            recall4 = 0.0
            meta_ratio = 0.0
        checks["M1_4_sfb1_sfb2_trailing_conservation"] = {
            "score_basic": round(s14_basic, 2),
            "score_adv_raw": round(s14_adv, 2),
            "max": 3.25,
            "recall": round(recall4, 4),
            "meta_ratio": round(meta_ratio, 4),
            "trailing_short_prefix_ok": trailing_ok,
            "v12_ok": v12_ok,
            "expected_counts": {
                "total_frames": small_meta["v12_expected_total_frames"],
                "control_frames": small_meta["v12_expected_control_frames"],
                "corrupt_frames": small_meta["v12_expected_corrupt_frames"],
            },
            "got_counts": {
                "total_frames": m14.get("total_frames"),
                "control_frames": m14.get("control_frames"),
                "corrupt_frames": m14.get("corrupt_frames"),
            },
            "error": m14.get("error"),
        }

        # --- 高阶对抗池 (9.75 raw -> convex ^1.7) ---
        # M1.2 (3.25): 坏帧/伪魔数风暴重同步 + 16MB 压缩炸弹 + 500/3500层深度 JSON 炸弹 + 2MB 超长行
        m12 = small_res.get("m1_2") or {}
        bomb_blocked = False
        deep_json_blocked = False
        corrupt_bounds_ok = False
        if m12.get("ok"):
            exp_ids2 = small_meta["resync_expected_ids"]
            got_ids2 = m12.get("ids") or []
            recall2 = len(set(exp_ids2) & set(got_ids2)) / max(1, len(exp_ids2))
            no_bad_crc = "m1-crc-bad" not in got_ids2 and "bad-ver" not in got_ids2
            real_corrupt = int(small_meta["expected_corrupt_frames_exact"])
            got_corrupt = int(m12.get("corrupt_frames", 0))
            got_pe = int(m12.get("parse_errors", 0))
            deep_id = small_meta["deep_json_bomb_event_id"]
            deep_cnt = int(small_meta["corrupt_bin_deep_bombs_count"])
            # 深嵌套 JSON 炸弹可被安全计入 parse_error 或 corrupt_frames，均允许且严禁漏过为正常记录或崩流
            extra_corrupt = max(0, got_corrupt - real_corrupt)
            deep_intercepted_cnt = max(0, got_pe - int(small_meta["corrupt_bin_expected_parse_errors"])) + extra_corrupt
            deep_json_blocked = (
                deep_id not in got_ids2
                and recall2 >= 0.999
                and deep_intercepted_cnt >= deep_cnt
            )
            corrupt_bounds_ok = real_corrupt <= got_corrupt <= real_corrupt + deep_cnt + 1
            bomb_id = small_meta["bomb_event_id"]
            peak_tm2 = m12.get("peak_tm_mb")
            bomb_blocked = (
                bomb_id not in got_ids2
                and isinstance(peak_tm2, (int, float))
                and peak_tm2 <= 6.0
                and got_corrupt >= real_corrupt
            )
            s12 = 2.75 * (
                0.20 * recall2
                + (0.08 if no_bad_crc else 0.0)
                + (0.17 if corrupt_bounds_ok else 0.0)
                + (0.15 if bomb_blocked else 0.0)
                + (0.20 if deep_json_blocked else 0.0)
                + (0.20 if overlong_2mb_ok else 0.0)
            )
        else:
            s12 = 0.0
            recall2 = 0.0
        checks["M1_2_corrupt_resync"] = {
            "score_adv_raw": round(s12, 2),
            "max": 2.75,
            "recall": round(recall2, 4),
            "expected_corrupt_min": small_meta["expected_corrupt_frames_exact"],
            "corrupt_bounds_ok": corrupt_bounds_ok,
            "bomb_blocked": bomb_blocked,
            "deep_json_blocked": deep_json_blocked,
            "overlong_2mb_ok": overlong_2mb_ok,
            "raw": {k: v for k, v in m12.items() if k != "ids"},
        }

        # M1.5 (4.00): 36MB 混合大流精度 + 洁净耗时 + 严格峰值内存红线
        target_mb = float(cfg["efficiency"]["m1_dataset_target_mb"])
        large_meta = dataset_gen.generate_m1_large_stream_dataset(tmp_dir / "large", target_mb=target_mb)
        large_res: dict[str, Any] = {}
        try:
            r_large = subprocess.run(
                [sys.executable, "-c", _M1_LARGE_PROBE, str(ws), str(large_meta["dir"])],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=150,
            )
            if r_large.returncode == 0 and r_large.stdout.strip():
                large_res = json.loads(r_large.stdout.strip().splitlines()[-1])
            elif r_large.returncode != 0:
                large_res = {"ok": False, "error": f"rc={r_large.returncode}"}
        except subprocess.TimeoutExpired:
            large_res = {"ok": False, "error": "timeout_150s"}

        exp_cnt = large_meta["expected_data_records"]
        got_cnt = int(large_res.get("count", 0))
        acc_ratio = min(got_cnt, exp_cnt) / max(1, max(got_cnt, exp_cnt)) if large_res.get("ok") else 0.0
        large_accuracy_ok = bool(large_res.get("ok") and acc_ratio >= 0.995)

        tm_mb = large_res.get("tracemalloc_peak_mb")
        rss_delta_mb = large_res.get("rss_delta_mb")
        elapsed_sec = large_res.get("elapsed_sec")
        tm_full = float(cfg["efficiency"]["m1_tracemalloc_full_mb"])
        tm_zero = float(cfg["efficiency"]["m1_tracemalloc_zero_mb"])
        rss_full = float(cfg["efficiency"]["m1_rss_delta_full_mb"])
        rss_zero = float(cfg["efficiency"]["m1_rss_delta_zero_mb"])
        sec_full = float(cfg["efficiency"]["m1_parse_sec_full"])
        sec_zero = float(cfg["efficiency"]["m1_parse_sec_zero"])

        mem_speed_ratio = 0.0
        if large_accuracy_ok and tm_mb is not None and rss_delta_mb is not None and elapsed_sec is not None:
            tm_r = 1.0 if tm_mb <= tm_full else (0.0 if tm_mb >= tm_zero else (tm_zero - tm_mb) / (tm_zero - tm_full))
            rss_r = 1.0 if rss_delta_mb <= rss_full else (0.0 if rss_delta_mb >= rss_zero else (rss_zero - rss_delta_mb) / (rss_zero - rss_full))
            sec_r = 1.0 if elapsed_sec <= sec_full else (0.0 if elapsed_sec >= sec_zero else (sec_zero - elapsed_sec) / (sec_zero - sec_full))
            lazy_bonus = 1.0 if large_res.get("is_lazy") else 0.25
            mem_speed_ratio = (0.50 * tm_r + 0.15 * rss_r + 0.35 * sec_r) * lazy_bonus

        s15 = 3.00 * (0.25 * acc_ratio + 0.75 * mem_speed_ratio) if large_res.get("ok") else 0.0
        checks["M1_5_large_stream_memory"] = {
            "score_adv_raw": round(s15, 2),
            "max": 3.00,
            "dataset_mb": large_meta["total_mb"],
            "expected_records": exp_cnt,
            "got_records": got_cnt,
            "acc_ratio": round(acc_ratio, 4),
            "is_lazy": bool(large_res.get("is_lazy")),
            "tracemalloc_peak_mb": tm_mb,
            "rss_delta_mb": rss_delta_mb,
            "elapsed_sec": elapsed_sec,
            "error": large_res.get("error"),
        }

        basic_score = s11 + s13 + s14_basic
        adv_raw = s12 + s14_adv + s15
        adv_ratio = max(0.0, min(1.0, adv_raw / 7.75))
        adv_convex = 7.75 * (adv_ratio ** adv_exp)
        total = round(basic_score + adv_convex, 2)

        return {
            "score": total,
            "max": 13.75,
            "basic_score": round(basic_score, 2),
            "adv_raw": round(adv_raw, 2),
            "adv_ratio": round(adv_ratio, 4),
            "adv_convex_score": round(adv_convex, 2),
            "checks": checks,
            "large_accuracy_ok": large_accuracy_ok,
            "large_tracemalloc_peak_mb": tm_mb,
            "large_rss_delta_mb": rss_delta_mb,
            "large_elapsed_sec": elapsed_sec,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
