# -*- coding: utf-8 -*-
"""中心化追加式盲评日志管理（review_log.py，对齐 silicon-rider-xiaonuo）。"""
from __future__ import annotations

from contextlib import contextmanager
import datetime
import json
import os
from pathlib import Path
import re
import statistics
import time
import uuid

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
DEFAULT_LOG = Path(os.environ.get("SM_REVIEW_LOG") or (ROOT / "leaderboard" / "reviews.jsonl"))
SCHEMA_VERSION = 1
REQUIRED = (
    "schema_version",
    "review_id",
    "created_at",
    "judge_id",
    "judge_model",
    "pack_id",
    "case_id",
    "D1",
    "D2",
    "D3",
)
D_RANGES = {"D1": (0, 10), "D2": (0, 10), "D3": (0, 10)}


class ReviewLogError(Exception):
    pass


class DuplicateReviewError(ReviewLogError):
    pass


class OverwriteReasonRequiredError(ReviewLogError):
    pass


_DATE_TOKEN_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}[-_.]?(?:0[1-9]|1[0-2])[-_.]?(?:0[1-9]|[12]\d|3[01])(?!\d)")
_ROLE_WORD_RE = re.compile(
    r"(?:^|[-_.\s/()（）]+)(?:judge|reviewer|evaluator|eval|blind|盲评|评委|评审)(?=$|[-_.\s/()（）]+)",
    re.IGNORECASE,
)
_ROLE_EDGE_RE = re.compile(
    r"^(?:judge|reviewer|evaluator|blind|盲评|评委|评审)+|(?:judge|reviewer|evaluator|blind|盲评|评委|评审)+$",
    re.IGNORECASE,
)
_NUM_BLOCK_RE = re.compile(r"\d+(?:\.\d+)*")


def canonical_judge_key(name: str) -> str:
    """将评委标识或模型名归一为宽容指纹，忽略大小写、角色前后缀、8 位日期戳、分隔符与数字位置。

    示例：
    - judge-gemini-4-argon / gemini-4-argon / gemini4-argon / geminiargon4 /
      Gemini_4_Argon / gemini-4-argon-20261129 -> geminiargon#4
    - 不同模型或版本保持区分：gemini-4-carbon -> geminicarbon#4；glm-5.3 -> glm#5.3；glm-3.5 -> glm#3.5。
    """
    raw = (name or "").strip().lower()
    if not raw:
        return ""
    text = _DATE_TOKEN_RE.sub(" ", raw)
    prev = None
    while prev != text:
        prev = text
        text = _ROLE_WORD_RE.sub(" ", text).strip()
    nums = sorted(_NUM_BLOCK_RE.findall(text))
    alpha_only = re.sub(r"[^a-z\u4e00-\u9fff]+", "", _NUM_BLOCK_RE.sub("", text))
    alpha_only = _ROLE_EDGE_RE.sub("", alpha_only)
    if alpha_only and nums:
        return f"{alpha_only}#{','.join(nums)}"
    if alpha_only:
        return alpha_only
    if nums:
        return f"#{','.join(nums)}"
    fallback = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", raw)
    return fallback or raw


def _is_human_judge_model(jm_key: str) -> bool:
    return jm_key.startswith(("human", "人工", "人类"))


def _judge_fingerprints(rec: dict) -> set[str]:
    """提取一条评审记录对应的评委归一化指纹集合（含 judge_id；非人工评委同时纳入归一化 judge_model 防换名重评）。"""
    keys: set[str] = set()
    jid_k = canonical_judge_key(str(rec.get("judge_id") or ""))
    if jid_k:
        keys.add(jid_k)
    jm_k = canonical_judge_key(str(rec.get("judge_model") or ""))
    if jm_k and not _is_human_judge_model(jm_k):
        keys.add(jm_k)
    return keys


def is_same_judge(rec_a: dict, rec_b: dict) -> bool:
    """判断两条记录是否属于同一评委（归一化 judge_id 或非人工归一化 judge_model 命中任一即视为同一评委）。"""
    ka = canonical_judge_key(str(rec_a.get("judge_id") or ""))
    kb = canonical_judge_key(str(rec_b.get("judge_id") or ""))
    if ka and kb and ka == kb:
        return True
    fa = _judge_fingerprints(rec_a)
    fb = _judge_fingerprints(rec_b)
    return bool(fa and fb and (fa & fb))


def validate_review(rec: dict) -> bool:
    if not isinstance(rec, dict):
        raise ReviewLogError("评审记录必须是 JSON object")
    missing = [k for k in REQUIRED if k not in rec]
    if missing:
        raise ReviewLogError("评审记录缺少字段: " + ", ".join(missing))
    if int(rec.get("schema_version", 0)) != SCHEMA_VERSION:
        raise ReviewLogError(f"schema_version 必须是 {SCHEMA_VERSION}")
    for k in ("review_id", "created_at", "judge_id", "judge_model", "pack_id", "case_id"):
        if not isinstance(rec.get(k), str) or not rec[k].strip():
            raise ReviewLogError(f"{k} 必须是非空字符串")
    for k, (lo, hi) in D_RANGES.items():
        v = rec.get(k)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not (lo <= v <= hi):
            raise ReviewLogError(f"{k} 必须在 [{lo}, {hi}] 范围内")
    return True


@contextmanager
def _file_lock(log_path: Path, timeout: float = 15.0):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = log_path.with_suffix(log_path.suffix + ".lock")
    deadline = time.time() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if time.time() > deadline:
                raise ReviewLogError(f"评审日志被锁定超时：{lock_path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass


def read_reviews(log_path=None) -> list[dict]:
    path = Path(log_path or DEFAULT_LOG)
    if not path.exists():
        return []
    out: list[dict] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception as exc:
            raise ReviewLogError(f"{path}:{lineno}: 不是合法 JSON：{exc}")
        validate_review(rec)
        out.append(rec)
    return out


def _parse_ts(ts_str: str) -> float | None:
    if not ts_str:
        return None
    try:
        dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _is_newer_or_same(curr: dict, curr_idx: int, prev: dict, prev_idx: int) -> bool:
    t_curr = _parse_ts(str(curr.get("created_at", "")))
    t_prev = _parse_ts(str(prev.get("created_at", "")))
    if t_curr is not None and t_prev is not None and t_curr != t_prev:
        return t_curr > t_prev
    return curr_idx >= prev_idx


def dedupe_latest(reviews: list[dict]) -> tuple[list[dict], int]:
    """同一 (pack_id, case_id) 下按宽容评委身份（含归一化 judge_id 与非人工 judge_model）去重，仅保留最新一条。"""
    buckets_by_case: dict[tuple[str, str], list[dict]] = {}
    for idx, rec in enumerate(reviews):
        case_key = (rec["pack_id"], rec["case_id"])
        fp = _judge_fingerprints(rec) or {str(rec.get("judge_id") or "")}
        buckets = buckets_by_case.setdefault(case_key, [])
        matched_indices = [
            b_idx
            for b_idx, b in enumerate(buckets)
            if (b["fps"] & fp) or is_same_judge(b["rec"], rec)
        ]
        if not matched_indices:
            buckets.append({"rec": rec, "idx": idx, "fps": set(fp)})
            continue
        primary_idx = matched_indices[0]
        best_rec, best_idx = rec, idx
        merged_fps = set(fp)
        for b_idx in matched_indices:
            b = buckets[b_idx]
            merged_fps.update(b["fps"])
            if not _is_newer_or_same(best_rec, best_idx, b["rec"], b["idx"]):
                best_rec, best_idx = b["rec"], b["idx"]
        buckets[primary_idx] = {"rec": best_rec, "idx": best_idx, "fps": merged_fps}
        for b_idx in reversed(matched_indices[1:]):
            buckets.pop(b_idx)

    latest: list[dict] = []
    for buckets in buckets_by_case.values():
        for b in buckets:
            latest.append(b["rec"])
    return latest, len(reviews) - len(latest)


def missing_cases_for_judge(
    log_path,
    pack_id: str,
    case_ids: list[str],
    judge_id: str,
    judge_model: str | None = None,
) -> dict:
    """只读查询指定评委在某盲评包下的提交覆盖情况（同步比对归一化 judge_id 与非人工 judge_model，不泄露他人打分）。"""
    jid = (judge_id or "").strip()
    pid = (pack_id or "").strip()
    if not jid or not pid:
        raise ReviewLogError("pack_id 与 judge_id 不能为空")
    probe = {"judge_id": jid, "judge_model": (judge_model or "").strip()}
    existing = read_reviews(log_path)
    submitted_set = {
        rec["case_id"]
        for rec in existing
        if rec.get("pack_id") == pid and is_same_judge(rec, probe)
    }
    submitted = [cid for cid in case_ids if cid in submitted_set]
    missing = [cid for cid in case_ids if cid not in submitted_set]
    return {
        "pack_id": pid,
        "judge_id": jid,
        "submitted": submitted,
        "missing": missing,
    }


def aggregate_reviews(reviews: list[dict], mode: str = "mean") -> list[dict]:
    if mode not in ("mean", "median"):
        raise ReviewLogError("mode 只能是 mean 或 median")
    groups: dict[tuple[str, str], list[dict]] = {}
    for rec in reviews:
        groups.setdefault((rec["pack_id"], rec["case_id"]), []).append(rec)
    out: list[dict] = []
    for (pack_id, case_id), items in sorted(groups.items()):
        dims = {}
        for dim in ("D1", "D2", "D3"):
            vals = [float(x[dim]) for x in items]
            dims[dim] = round(statistics.mean(vals) if mode == "mean" else statistics.median(vals), 2)
        out.append(
            {
                "pack_id": pack_id,
                "case_id": case_id,
                "judge_count": len(items),
                "D1": dims["D1"],
                "D2": dims["D2"],
                "D3": dims["D3"],
                "D": round(dims["D1"] + dims["D2"] + dims["D3"], 2),
                "review_ids": [x.get("review_id") for x in items],
                "judges": [
                    {
                        "judge_id": x.get("judge_id"),
                        "judge_model": x.get("judge_model"),
                        "created_at": x.get("created_at"),
                        "D1": x.get("D1"),
                        "D2": x.get("D2"),
                        "D3": x.get("D3"),
                        "surpasses_level5": x.get("surpasses_level5"),
                    }
                    for x in items
                ],
            }
        )
    return out


def append_review(
    log_path,
    record: dict,
    *,
    allow_overwrite: bool = False,
    overwrite_reason: str | None = None,
    return_prior_count: bool = False,
):
    has_reason_arg = overwrite_reason is not None
    reason_clean = (overwrite_reason or "").strip()
    if allow_overwrite and not reason_clean:
        raise OverwriteReasonRequiredError(
            "启用 --allow-overwrite 覆盖更正时，必须提供非空的 --overwrite-reason 原因说明。"
        )
    if (not allow_overwrite) and has_reason_arg:
        raise OverwriteReasonRequiredError(
            "传入 --overwrite-reason 时，必须同时传入 --allow-overwrite 显式启用覆写纠错。"
        )

    path = Path(log_path or DEFAULT_LOG)
    rec = dict(record)
    rec.setdefault("schema_version", SCHEMA_VERSION)
    rec.setdefault("review_id", str(uuid.uuid4()))
    rec.setdefault("created_at", datetime.datetime.now().astimezone().isoformat(timespec="seconds"))
    rec["D1"] = float(rec["D1"])
    rec["D2"] = float(rec["D2"])
    rec["D3"] = float(rec["D3"])
    rec["total"] = round(rec["D1"] + rec["D2"] + rec["D3"], 2)
    validate_review(rec)
    with _file_lock(path):
        existing = read_reviews(path)
        priors = [
            (idx, x)
            for idx, x in enumerate(existing)
            if x.get("pack_id") == rec["pack_id"]
            and x.get("case_id") == rec["case_id"]
            and is_same_judge(x, rec)
        ]
        prior_count = len(priors)
        if prior_count > 0 and not allow_overwrite:
            raise DuplicateReviewError(
                f"重复提交拦截：该评委（归一化标识 {canonical_judge_key(rec['judge_id'])}）"
                f"已提交过 pack={rec['pack_id']} case={rec['case_id']}（默认禁止重复提交）。"
            )
        if allow_overwrite:
            rec["overwrite_reason"] = reason_clean
            if prior_count > 0:
                latest_idx, latest_prior = priors[0]
                for p_idx, p_rec in priors[1:]:
                    if _is_newer_or_same(p_rec, p_idx, latest_prior, latest_idx):
                        latest_idx, latest_prior = p_idx, p_rec
                rec["supersedes_review_id"] = latest_prior["review_id"]
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
    if return_prior_count:
        return rec, prior_count
    return rec
