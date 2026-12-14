# -*- coding: utf-8 -*-
"""中心化、追加式评审日志的读写与聚合工具。

默认一案一评防重：同一评委对同一案例默认仅允许提交一次，重复提交直接拒绝；
仅当确需纠错并显式传入允许覆盖及更正原因时，才允许以追加方式写入更正记录，
聚合与出榜时按 (pack_id, case_id, judge_id) 自动保留最新一条实时生效。
"""
from pathlib import Path
import os, re, sys, json, time, uuid, statistics, datetime
from contextlib import contextmanager

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
DEFAULT_LOG = Path(os.environ.get("SR_REVIEW_LOG") or (ROOT / "leaderboard" / "reviews.jsonl"))
SCHEMA_VERSION = 1
REQUIRED = ("schema_version", "review_id", "created_at", "judge_id", "judge_model",
            "pack_id", "case_id", "D1", "D2", "D3")
D_RANGES = {"D1": (0, 11), "D2": (0, 10), "D3": (0, 9)}


class ReviewLogError(Exception):
    pass


class DuplicateReviewError(ReviewLogError):
    pass


class OverwriteReasonError(ReviewLogError):
    pass


_DATE_TOKEN_RE = re.compile(r"(?<!\d)20\d{2}[-_.]?(?:0[1-9]|1[0-2])[-_.]?(?:0[1-9]|[12]\d|3[01])(?!\d)")
_ROLE_WORD_RE = re.compile(r"(?:^|[-_.\s/()（）]+)(?:judge|reviewer|evaluator|eval|blind|评委|评审)(?=$|[-_.\s/()（）]+)", re.IGNORECASE)
_ROLE_EDGE_RE = re.compile(r"^(?:judge|reviewer|evaluator|blind|评委|评审)+|(?:judge|reviewer|evaluator|blind|评委|评审)+$", re.IGNORECASE)
_NUM_BLOCK_RE = re.compile(r"\d+(?:\.\d+)*")


def canonical_judge_key(name: str) -> str:
    """将评委标识或模型名归一为宽容指纹，忽略大小写、角色前后缀、日期戳、分隔符及数字位置。

    示例：judge-gemini-4-argon / gemini-4-argon / gemini4-argon / geminiargon4 -> geminiargon#4
    不同模型或不同版本保持区分：gemini-4-carbon -> geminicarbon#4，glm-5.3 -> glm#5.3，glm-3.5 -> glm#3.5。
    """
    raw = (name or "").strip().lower()
    if not raw:
        return ""
    text = _DATE_TOKEN_RE.sub(" ", raw)
    # 反复剥离独立角色词（如 judge- / -judge / _blind_）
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


def _judge_fingerprints(rec: dict) -> set[str]:
    """提取一条评审记录对应的评委归一化指纹集合（含 judge_id；若 judge_model 非人工通用名也纳入防换名检查）。"""
    keys = set()
    jid_k = canonical_judge_key(rec.get("judge_id", ""))
    if jid_k:
        keys.add(jid_k)
    jm_k = canonical_judge_key(rec.get("judge_model", ""))
    if jm_k and not jm_k.startswith("human") and not jm_k.startswith("人工"):
        keys.add(jm_k)
    return keys


def is_same_judge(rec_a: dict, rec_b: dict) -> bool:
    """判断两条记录是否属于同一评委（宽容归一化匹配 judge_id，或非人工同名模型防换名重复）。"""
    ka = canonical_judge_key(rec_a.get("judge_id", ""))
    kb = canonical_judge_key(rec_b.get("judge_id", ""))
    if ka and kb and ka == kb:
        return True
    fa = _judge_fingerprints(rec_a)
    fb = _judge_fingerprints(rec_b)
    return bool(fa and fb and (fa & fb))


def validate_review(rec):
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
        if not isinstance(v, (int, float)) or not (lo <= v <= hi):
            raise ReviewLogError(f"{k} 必须在 [{lo}, {hi}] 范围内")
    return True


@contextmanager
def _file_lock(log_path: Path, timeout=15.0):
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


def read_reviews(log_path=None):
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
            raise ReviewLogError(f"{path}:{lineno}: 不是合法 JSON：{e}")
        try:
            validate_review(rec)
        except ReviewLogError as e:
            raise ReviewLogError(f"{path}:{lineno}: {e}")
        out.append(rec)
    return out


def _parse_ts(ts_str: str):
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


def dedupe_latest(reviews):
    """同一 (pack_id, case_id, 归一化评委指纹) 只保留最新一条（时间戳优先，同秒按文件追加顺序取最后一条）。"""
    by_key = {}
    for idx, rec in enumerate(reviews):
        jkey = canonical_judge_key(rec.get("judge_id", "")) or rec["judge_id"]
        key = (rec["pack_id"], rec["case_id"], jkey)
        prev_pair = by_key.get(key)
        if prev_pair is None or _is_newer_or_same(rec, idx, prev_pair[0], prev_pair[1]):
            by_key[key] = (rec, idx)
    return [pair[0] for pair in by_key.values()], len(reviews) - len(by_key)


def aggregate_reviews(reviews, mode="mean"):
    """按 pack_id + case_id 聚合；mode=mean/median。"""
    if mode not in ("mean", "median"):
        raise ReviewLogError("mode 只能是 mean 或 median")
    groups = {}
    for rec in reviews:
        groups.setdefault((rec["pack_id"], rec["case_id"]), []).append(rec)
    out = []
    for (pack_id, case_id), items in sorted(groups.items()):
        dims = {}
        for dim in ("D1", "D2", "D3"):
            vals = [float(x[dim]) for x in items]
            dims[dim] = round(statistics.mean(vals) if mode == "mean" else statistics.median(vals), 2)
        out.append({
            "pack_id": pack_id,
            "case_id": case_id,
            "judge_count": len(items),
            "D1": dims["D1"], "D2": dims["D2"], "D3": dims["D3"],
            "D": round(dims["D1"] + dims["D2"] + dims["D3"], 2),
            "review_ids": [x.get("review_id") for x in items],
            "judges": [{"judge_id": x.get("judge_id"), "judge_model": x.get("judge_model"),
                        "created_at": x.get("created_at"), "D1": x.get("D1"),
                        "D2": x.get("D2"), "D3": x.get("D3")} for x in items],
        })
    return out


def missing_cases_for_judge(
    log_path,
    pack_id: str,
    case_ids: list[str],
    judge_id: str,
    judge_model: str | None = None,
) -> dict:
    """只读查询指定评委在某盲评包下的提交覆盖情况（按宽容评委指纹匹配，绝不返回任何分数或其他评委信息）。"""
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
        "judge_key": canonical_judge_key(jid),
        "total_cases": len(case_ids),
        "submitted": submitted,
        "missing": missing,
        "submitted_cases": submitted,
        "missing_cases": missing,
    }


def append_review(
    log_path,
    record,
    reject_duplicate=True,
    return_prior_count=False,
    overwrite_reason=None,
):
    """追加一条评审记录。

    默认 reject_duplicate=True：同一评委重复提交同一案例直接抛出 DuplicateReviewError。
    仅当显式 reject_duplicate=False（维护侧纠错更正）时，强制要求提供非空 overwrite_reason，
    若存在历史记录则在新记录中留存 overwrite_reason 与 supersedes_review_id 以供审计。
    """
    path = Path(log_path or DEFAULT_LOG)
    reason = (overwrite_reason if overwrite_reason is not None else record.get("overwrite_reason") or "").strip()
    if reject_duplicate and reason:
        raise OverwriteReasonError("提供 --overwrite-reason 时必须同时显式传入 --allow-overwrite。")
    if not reject_duplicate and not reason:
        raise OverwriteReasonError("使用 --allow-overwrite 覆盖已有评分时必须提供非空 --overwrite-reason。")

    rec = dict(record)
    rec.pop("overwrite_reason", None)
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
            x for x in existing
            if x.get("pack_id") == rec["pack_id"]
            and x.get("case_id") == rec["case_id"]
            and is_same_judge(x, rec)
        ]
        prior_count = len(priors)
        if prior_count > 0:
            if reject_duplicate:
                raise DuplicateReviewError(
                    f"该评委（归一化标识 {canonical_judge_key(rec['judge_id'])}）已提交过 pack={rec['pack_id']} case={rec['case_id']}；"
                    "正常流程默认拒绝重复提交，如确需维护侧纠错更正请显式传入 --allow-overwrite --overwrite-reason \"<原因>\"。"
                )
            latest_priors, _ = dedupe_latest(priors)
            rec["overwrite_reason"] = reason
            if latest_priors:
                rec["supersedes_review_id"] = latest_priors[0].get("review_id")
        elif not reject_duplicate:
            rec["overwrite_reason"] = reason
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
    if return_prior_count:
        return rec, prior_count
    return rec
