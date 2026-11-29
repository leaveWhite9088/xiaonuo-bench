# -*- coding: utf-8 -*-
"""中心化、追加式评审日志的读写与聚合工具。

默认一案一评防重：同一评委对同一案例默认仅允许提交一次，重复提交直接拒绝；
仅当确需纠错并显式传入允许覆盖及更正原因时，才允许以追加方式写入更正记录，
聚合与出榜时按 (pack_id, case_id, judge_id) 自动保留最新一条实时生效。
"""
from pathlib import Path
import os, sys, json, time, uuid, statistics, datetime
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
    """同一 (pack_id, case_id, judge_id) 只保留最新一条（时间戳优先，同秒按文件追加顺序取最后一条）。"""
    by_key = {}
    for idx, rec in enumerate(reviews):
        key = (rec["pack_id"], rec["case_id"], rec["judge_id"])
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


def missing_cases_for_judge(log_path, pack_id: str, case_ids: list[str], judge_id: str) -> dict:
    """只读查询指定评委在某盲评包下的提交覆盖情况（绝不返回任何分数或其他评委信息）。"""
    jid = (judge_id or "").strip()
    pid = (pack_id or "").strip()
    if not jid or not pid:
        raise ReviewLogError("pack_id 与 judge_id 不能为空")
    existing = read_reviews(log_path)
    submitted_set = {
        rec["case_id"]
        for rec in existing
        if rec.get("pack_id") == pid and rec.get("judge_id") == jid
    }
    submitted = [cid for cid in case_ids if cid in submitted_set]
    missing = [cid for cid in case_ids if cid not in submitted_set]
    return {
        "pack_id": pid,
        "judge_id": jid,
        "total_cases": len(case_ids),
        "submitted_cases": submitted,
        "missing_cases": missing,
    }


def append_review(
    log_path,
    record,
    reject_duplicate=True,
    return_prior_count=False,
    override_reason=None,
):
    """追加一条评审记录。

    默认 reject_duplicate=True：同一评委重复提交同一案例直接抛出 DuplicateReviewError。
    仅当显式 reject_duplicate=False（纠错更正）且存在历史记录时，要求提供非空 override_reason，
    并在新记录中留存 override_reason 与 supersedes_review_id 以供审计。
    """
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
        key = (rec["pack_id"], rec["case_id"], rec["judge_id"])
        priors = [x for x in existing if (x["pack_id"], x["case_id"], x["judge_id"]) == key]
        prior_count = len(priors)
        if prior_count > 0:
            if reject_duplicate:
                raise DuplicateReviewError(
                    f"该评委已提交过 pack={rec['pack_id']} case={rec['case_id']}；"
                    "正常流程默认拒绝重复提交，如确需纠错更正请显式传入 --allow-override --override-reason \"<原因>\"。"
                )
            reason = (override_reason if override_reason is not None else rec.get("override_reason") or "").strip()
            if not reason:
                raise ReviewLogError(
                    f"更正已有评审记录（pack={rec['pack_id']} case={rec['case_id']}）必须提供非空 --override-reason。"
                )
            latest_priors, _ = dedupe_latest(priors)
            rec["override_reason"] = reason
            if latest_priors:
                rec["supersedes_review_id"] = latest_priors[0].get("review_id")
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
    if return_prior_count:
        return rec, prior_count
    return rec
