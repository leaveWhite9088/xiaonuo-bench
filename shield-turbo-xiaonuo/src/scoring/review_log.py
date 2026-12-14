# -*- coding: utf-8 -*-
"""中心化追加式盲评日志读写与聚合（对齐 silicon-rider-xiaonuo）。

核心原则：
1. 默认一案一评防重：按 (pack_id, case_id, judge_id) 作为唯一键，默认拒绝同一评委重复提交；
2. 仅人工显式纠错放行：日志只追加、不修改历史行，仅当显式开启 allow_overwrite 并提供非空
   overwrite_reason 时才允许追加更正记录，并自动附带 supersedes_review_id 审计追溯字段；
3. 实时汇总生效：聚合与出榜时实时读取 JSONL，按 (pack_id, case_id, judge_id) 取最新一条生效；
4. 无泄密查缺：提供只读查缺接口，仅返回指定评委在指定盲评包下的已提交与缺失 case_id 清单。
"""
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
DEFAULT_LOG = Path(os.environ.get("ST_REVIEW_LOG") or (ROOT / "leaderboard" / "reviews.jsonl"))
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
D_RANGES = {"D1": (0.0, 11.0), "D2": (0.0, 10.0), "D3": (0.0, 9.0)}


class ReviewLogError(Exception):
    pass


class DuplicateReviewError(ReviewLogError):
    pass


class OverwriteReasonRequiredError(ReviewLogError):
    pass


_DATE8_RE = re.compile(r"(?<!\d)(?:19|20)\d{6}(?!\d)")
_DATE_DASH_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}[-_/](?:0[1-9]|1[0-2])[-_/](?:0[1-9]|[12]\d|3[01])(?!\d)")
_ROLE_TOKEN_RE = re.compile(r"(?:blind|judge|reviewer|evaluator|评委|评审|盲评)", re.IGNORECASE)
_HUMAN_MODEL_TOKENS = {"human", "manual", "person", "expert", "人工", "人类", "人工评委", "人类评委"}


def is_human_judge_model(judge_model: str | None) -> bool:
    """判断评委模型标识是否代表人工评委（人工评委不按模型名跨 judge_id 合并）。"""
    raw = str(judge_model or "").strip().lower()
    if not raw:
        return True
    compact = re.sub(r"[\s_\-./:()（）]+", "", raw)
    if compact in _HUMAN_MODEL_TOKENS:
        return True
    parts = [p for p in re.split(r"[\s_\-./:()（）]+", raw) if p]
    return bool(parts) and all(p in _HUMAN_MODEL_TOKENS for p in parts)


def normalize_judge_identity(raw: str | None) -> str:
    """宽容评委身份归一化：
    1. 转小写并剥离 8 位日期戳（及 YYYY-MM-DD 形式日期）；
    2. 剥离常见角色前后缀/词元（judge、reviewer、blind、评委、评审等）；
    3. 保留带小数点的完整版本号/数字段并排序，与去分隔符后的字母骨架拼接为指纹。
       保证 judge-gemini-4-argon / gemini-4-argon / gemini4-argon / geminiargon4 /
       Gemini_4_Argon / gemini-4-argon-20261129 全部归一；同时保持 argon vs carbon、
       5.3 vs 3.5 的严格区分。
    """
    text = str(raw or "").strip().lower()
    if not text:
        return ""

    cleaned = _DATE_DASH_RE.sub(" ", text)
    cleaned = _DATE8_RE.sub(" ", cleaned)
    cleaned = _ROLE_TOKEN_RE.sub(" ", cleaned)

    # 提取完整版本号/数字段（保留小数点顺序，确保 5.3 与 3.5 不混淆），再排序
    nums = sorted(re.findall(r"\d+(?:\.\d+)*", cleaned))
    # 去掉数字与分隔符，仅保留字母与汉字骨架
    alpha = "".join(re.findall(r"[a-z\u4e00-\u9fff]+", cleaned))

    if not alpha and not nums:
        # 极端情况（如原值仅为 "judge"）退回原始去分隔符小写串，避免空键冲突
        fallback = "".join(re.findall(r"[a-z0-9\u4e00-\u9fff]+", text))
        return fallback
    return f"{alpha}|{'+'.join(nums)}"


def judge_identity_keys(judge_id: str | None, judge_model: str | None = None) -> set[str]:
    """提取用于防重、查缺与去重的评委身份指纹集合（含归一化 judge_id 及非人工归一化 judge_model）。"""
    keys: set[str] = set()
    id_key = normalize_judge_identity(judge_id)
    if id_key:
        keys.add(id_key)
    if judge_model and not is_human_judge_model(judge_model):
        model_key = normalize_judge_identity(judge_model)
        if model_key:
            keys.add(model_key)
    return keys


def _is_same_judge(
    judge_id_a: str | None,
    judge_model_a: str | None,
    judge_id_b: str | None,
    judge_model_b: str | None,
) -> bool:
    keys_a = judge_identity_keys(judge_id_a, judge_model_a)
    keys_b = judge_identity_keys(judge_id_b, judge_model_b)
    return bool(keys_a and keys_b and (keys_a & keys_b))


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
        if not isinstance(v, (int, float)) or not (lo <= float(v) <= hi):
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


def read_reviews(log_path: str | Path | None = None) -> list[dict]:
    path = Path(log_path or DEFAULT_LOG)
    if not path.exists():
        return []
    out = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception as e:
            raise ReviewLogError(f"{path}:{lineno}: 不是合法 JSON：{e}") from e
        try:
            validate_review(rec)
        except ReviewLogError as e:
            raise ReviewLogError(f"{path}:{lineno}: {e}") from e
        out.append(rec)
    return out


def _parse_ts(ts_str: str) -> float | None:
    if not ts_str:
        return None
    try:
        dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=datetime.timezone.utc).timestamp()
        return dt.timestamp()
    except Exception:
        return None


def _is_newer_or_same(curr: dict, curr_idx: int, prev: dict, prev_idx: int) -> bool:
    t_curr = _parse_ts(str(curr.get("created_at", "")))
    t_prev = _parse_ts(str(prev.get("created_at", "")))
    if t_curr is not None and t_prev is not None:
        if t_curr != t_prev:
            return t_curr > t_prev
        return curr_idx >= prev_idx
    s_curr = str(curr.get("created_at", ""))
    s_prev = str(prev.get("created_at", ""))
    if s_curr != s_prev:
        return s_curr > s_prev
    return curr_idx >= prev_idx


def dedupe_latest(reviews: list[dict]) -> tuple[list[dict], int]:
    """同一 (pack_id, case_id) 下按宽容归一化评委身份（含非人工模型名）归并，只保留最新一条记录。"""
    # 每个 (pack_id, case_id) 维护若干评委簇: [identity_keys_set, latest_rec, latest_idx]
    clusters_by_case: dict[tuple[str, str], list[list]] = {}
    for idx, rec in enumerate(reviews):
        case_key = (rec["pack_id"], rec["case_id"])
        rec_keys = judge_identity_keys(rec.get("judge_id"), rec.get("judge_model"))
        clusters = clusters_by_case.setdefault(case_key, [])
        matched_indices = [i for i, cl in enumerate(clusters) if cl[0] & rec_keys]
        if not matched_indices:
            clusters.append([set(rec_keys), rec, idx])
            continue
        # 合并所有命中的簇（处理传递别名），保留时间戳/行号最新的记录
        merged_keys = set(rec_keys)
        best_rec, best_idx = rec, idx
        for mi in matched_indices:
            cl_keys, cl_rec, cl_idx = clusters[mi]
            merged_keys |= cl_keys
            if not _is_newer_or_same(best_rec, best_idx, cl_rec, cl_idx):
                best_rec, best_idx = cl_rec, cl_idx
        for mi in reversed(matched_indices[1:]):
            clusters.pop(mi)
        clusters[matched_indices[0]] = [merged_keys, best_rec, best_idx]

    kept = [cl[1] for clusters in clusters_by_case.values() for cl in clusters]
    return kept, len(reviews) - len(kept)


def aggregate_reviews(reviews: list[dict], mode: str = "mean") -> list[dict]:
    if mode not in ("mean", "median"):
        raise ReviewLogError("mode 只能是 mean 或 median")
    groups: dict[tuple[str, str], list[dict]] = {}
    for rec in reviews:
        groups.setdefault((rec["pack_id"], rec["case_id"]), []).append(rec)
    out = []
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
                    }
                    for x in items
                ],
            }
        )
    return out


def list_judge_case_status(
    log_path: str | Path | None,
    *,
    pack_id: str,
    case_ids: list[str],
    judge_id: str,
    judge_model: str | None = None,
) -> dict[str, object]:
    """只读查缺：仅返回指定评委在指定盲评包下的已提交与未提交 case_id 清单。

    比对时同步采用宽容评委身份归一化（judge_id 与非人工 judge_model 命中任一即视为同一评委）。
    安全红线：严禁返回任何分数、评语、时间戳或其他评委的存在与结果。
    """
    pid = str(pack_id or "").strip()
    jid = str(judge_id or "").strip()
    if not pid or not jid:
        raise ReviewLogError("pack_id 与 judge_id 均不能为空")

    reviews = read_reviews(log_path)
    submitted_set = {
        rec["case_id"]
        for rec in reviews
        if rec.get("pack_id") == pid
        and _is_same_judge(jid, judge_model, rec.get("judge_id"), rec.get("judge_model"))
    }
    ordered_cases = list(dict.fromkeys(str(c).strip() for c in case_ids if str(c).strip()))
    submitted = [cid for cid in ordered_cases if cid in submitted_set]
    missing = [cid for cid in ordered_cases if cid not in submitted_set]
    return {
        "pack_id": pid,
        "judge_id": jid,
        "submitted": submitted,
        "missing": missing,
    }


def append_review(
    log_path: str | Path | None,
    record: dict,
    *,
    allow_overwrite: bool = False,
    overwrite_reason: str | None = None,
    reject_duplicate: bool | None = None,
    return_prior_count: bool = False,
):
    path = Path(log_path or DEFAULT_LOG)
    rec = dict(record)
    rec.setdefault("schema_version", SCHEMA_VERSION)
    rec.setdefault("review_id", str(uuid.uuid4()))
    rec.setdefault("created_at", datetime.datetime.now().astimezone().isoformat(timespec="seconds"))
    rec["D1"] = round(float(rec["D1"]), 2)
    rec["D2"] = round(float(rec["D2"]), 2)
    rec["D3"] = round(float(rec["D3"]), 2)
    rec["total"] = round(rec["D1"] + rec["D2"] + rec["D3"], 2)
    validate_review(rec)

    if reject_duplicate is None:
        effective_allow_overwrite = bool(allow_overwrite)
    else:
        effective_allow_overwrite = bool(allow_overwrite or (not reject_duplicate))

    reason = str(overwrite_reason if overwrite_reason is not None else rec.get("overwrite_reason") or "").strip()
    if effective_allow_overwrite and not reason:
        raise OverwriteReasonRequiredError(
            "显式覆盖历史评审记录时必须填写非空更正原因（--overwrite-reason）。"
        )
    if not effective_allow_overwrite and reason:
        raise OverwriteReasonRequiredError("填写了更正原因但未显式开启允许覆盖开关（--allow-overwrite）。")

    with _file_lock(path):
        existing = read_reviews(path)
        prior_matches: list[tuple[dict, int]] = [
            (x, idx)
            for idx, x in enumerate(existing)
            if x["pack_id"] == rec["pack_id"]
            and x["case_id"] == rec["case_id"]
            and _is_same_judge(rec["judge_id"], rec.get("judge_model"), x.get("judge_id"), x.get("judge_model"))
        ]
        prior_count = len(prior_matches)
        if prior_count > 0:
            if not effective_allow_overwrite:
                raise DuplicateReviewError(
                    f"重复评分已被默认拒绝：评委 {rec['judge_id']} 已提交过 pack={rec['pack_id']} case={rec['case_id']}。"
                    "正常流程一评委一案仅可提交一次；若需降低主观波动，请引入其他模型家族的新评委取均值。"
                )
            latest_prior, latest_idx = prior_matches[0]
            for cand, cand_idx in prior_matches[1:]:
                if _is_newer_or_same(cand, cand_idx, latest_prior, latest_idx):
                    latest_prior, latest_idx = cand, cand_idx
            rec["overwrite_reason"] = reason
            rec["supersedes_review_id"] = latest_prior["review_id"]
        else:
            rec.pop("overwrite_reason", None)
            rec.pop("supersedes_review_id", None)

        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
    if return_prior_count:
        return rec, prior_count
    return rec
