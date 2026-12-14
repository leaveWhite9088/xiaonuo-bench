# -*- coding: utf-8 -*-
"""中心化、追加式盲评日志（leaderboard/reviews.jsonl）与运行生命周期台账读写工具。"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import datetime
import json
import os
import re
import statistics
import time
import uuid

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
DEFAULT_LOG = Path(os.environ.get("CH_REVIEW_LOG") or (ROOT / "leaderboard" / "reviews.jsonl"))
DEFAULT_RUNS_LOG = Path(os.environ.get("CH_RUNS_LOG") or (ROOT / "leaderboard" / "runs_log.jsonl"))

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
D_RANGES = {
    "D1": (0.0, 10.0),
    "D2": (0.0, 10.0),
    "D3": (0.0, 10.0),
}


class ReviewLogError(Exception):
    """评审日志校验或读写异常。"""


class DuplicateReviewError(ReviewLogError):
    """同一评委对同一匿名包 case 重复提交异常。"""


class OverwriteReasonError(ReviewLogError):
    """显式覆写开关与更正原因未成对提供或原因为空异常（对应退出码 3）。"""


_DATE_STAMP_RE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?!\d)"
)
_ROLE_TOKEN_EDGE_PREFIX_RE = re.compile(
    r"^[\s\-_./:]*(?:judge|reviewer|blind|评委|评审)(?:[\s\-_./:]+|(?=[a-z0-9\u4e00-\u9fff]))"
)
_ROLE_TOKEN_EDGE_SUFFIX_RE = re.compile(
    r"(?:[\s\-_./:]+|(?<=[a-z0-9\u4e00-\u9fff]))(?:judge|reviewer|blind|评委|评审)[\s\-_./:]*$"
)
_ROLE_TOKEN_BOUNDARY_RE = re.compile(
    r"(?:^|[\s\-_./:])(?:judge|reviewer|blind|评委|评审)(?=$|[\s\-_./:])"
)
_VERSION_OR_NUM_RE = re.compile(r"\d+(?:\.\d+)*")
_HUMAN_MODEL_MARKERS = {"human", "manual", "person", "人工", "人类", "专家"}


def normalize_judge_key(raw: str | None) -> str:
    """将评委标识或模型名归一化为抗换名、抗格式变体的稳定指纹。

    规则：
    1. 转小写并剥离 8 位日期戳（YYYYMMDD）；
    2. 剥离常见角色前后缀/独立词（judge、reviewer、blind、评委、评审）；
    3. 提取完整版本号/数字段（如 5.3、3.5、4）并排序，保留版本区分度；
    4. 去掉分隔符与数字后提取字母骨架，与排序后的数字段组合为指纹。
    """
    text = (raw or "").strip().lower()
    if not text:
        return ""
    cleaned = _DATE_STAMP_RE.sub(" ", text)
    # 剥离独立角色词及循环剥离前后缀角色词（避免把整个纯角色名清空）
    for _ in range(4):
        nxt = _ROLE_TOKEN_BOUNDARY_RE.sub(" ", cleaned)
        nxt = _ROLE_TOKEN_EDGE_PREFIX_RE.sub("", nxt)
        nxt = _ROLE_TOKEN_EDGE_SUFFIX_RE.sub("", nxt)
        nxt = nxt.strip(" -_./:")
        if not nxt or nxt == cleaned:
            break
        cleaned = nxt
    target = cleaned or text
    nums = sorted(_VERSION_OR_NUM_RE.findall(target))
    without_nums = _VERSION_OR_NUM_RE.sub("", target)
    alpha = "".join(ch for ch in without_nums if ch.isalpha())
    if alpha and nums:
        return f"{alpha}|{','.join(nums)}"
    if alpha:
        return alpha
    if nums:
        return f"#{','.join(nums)}"
    return re.sub(r"[\s\-_./:]+", "", text)


def is_human_judge_model(judge_model: str | None) -> bool:
    """判断评委模型标识是否属于人工评委（人工评委仅按评委标识去重，不按模型名合并）。"""
    text = (judge_model or "").strip().lower()
    if not text:
        return False
    tokens = [t for t in re.split(r"[\s\-_./:()（）]+", text) if t]
    if any(t in _HUMAN_MODEL_MARKERS for t in tokens):
        return True
    norm = normalize_judge_key(text)
    alpha = norm.split("|", 1)[0]
    return alpha in _HUMAN_MODEL_MARKERS


def judge_identity_keys(judge_id: str | None, judge_model: str | None = None) -> set[str]:
    """返回评委防重/查缺/去重比对用的身份指纹集合（含归一化评委标识及非人工归一化模型名）。"""
    keys: set[str] = set()
    id_key = normalize_judge_key(judge_id)
    if id_key:
        keys.add(id_key)
    if judge_model and not is_human_judge_model(judge_model):
        model_key = normalize_judge_key(judge_model)
        if model_key:
            keys.add(model_key)
    return keys


@contextmanager
def file_lock(target_path: Path, timeout: float = 15.0):
    """基于原子排他锁文件的跨进程写入保护。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target_path.with_suffix(target_path.suffix + ".lock")
    deadline = time.time() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if time.time() > deadline:
                raise ReviewLogError(f"日志文件锁定超时：{lock_path}")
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


def validate_review(rec: dict) -> bool:
    if not isinstance(rec, dict):
        raise ReviewLogError("评审记录必须是 JSON 对象")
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
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not (lo <= float(v) <= hi):
            raise ReviewLogError(f"{k} 必须在 [{lo}, {hi}] 范围内")
    for opt_k in ("overwrite_reason", "supersedes_review_id"):
        if opt_k in rec and rec[opt_k] is not None:
            if not isinstance(rec[opt_k], str) or not rec[opt_k].strip():
                raise ReviewLogError(f"{opt_k} 若存在则必须是非空字符串")
    return True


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
            raise ReviewLogError(f"{path}:{lineno}: 非法 JSON：{e}") from e
        try:
            validate_review(rec)
        except ReviewLogError as e:
            raise ReviewLogError(f"{path}:{lineno}: {e}") from e
        out.append(rec)
    return out


def dedupe_latest(reviews: list[dict]) -> tuple[list[dict], int]:
    """同一 (pack_id, case_id) 下按宽容评委身份指纹（归一化评委标识 / 非人工归一化模型名）仅保留最新提交的一条。"""
    clusters: list[dict] = []
    for rec in reviews:
        pc = (rec["pack_id"], rec["case_id"])
        rec_keys = judge_identity_keys(rec.get("judge_id"), rec.get("judge_model"))
        matched_indices = [
            idx
            for idx, cl in enumerate(clusters)
            if cl["pc"] == pc and bool(cl["keys"] & rec_keys)
        ]
        if not matched_indices:
            clusters.append({"pc": pc, "keys": set(rec_keys), "latest": rec})
            continue
        primary = clusters[matched_indices[0]]
        primary["keys"].update(rec_keys)
        if str(rec.get("created_at", "")) >= str(primary["latest"].get("created_at", "")):
            primary["latest"] = rec
        # 若跨别名桥接了多个旧簇，合并到主簇并保留最新记录
        for extra_idx in reversed(matched_indices[1:]):
            extra = clusters.pop(extra_idx)
            primary["keys"].update(extra["keys"])
            if str(extra["latest"].get("created_at", "")) > str(primary["latest"].get("created_at", "")):
                primary["latest"] = extra["latest"]
    kept = [cl["latest"] for cl in clusters]
    return kept, len(reviews) - len(kept)


def aggregate_reviews(reviews: list[dict], mode: str = "mean") -> list[dict]:
    """按 (pack_id, case_id) 聚合多位评委的 D1/D2/D3 评分。"""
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
                        "evidence": x.get("evidence", ""),
                        "note": x.get("note", ""),
                        **(
                            {
                                "overwrite_reason": x["overwrite_reason"],
                                "supersedes_review_id": x.get("supersedes_review_id"),
                            }
                            if x.get("overwrite_reason")
                            else {}
                        ),
                    }
                    for x in items
                ],
            }
        )
    return out


def query_judge_progress(
    log_path: str | Path | None,
    pack_id: str,
    case_ids: list[str],
    judge_id: str,
    judge_model: str | None = None,
) -> dict:
    """只读无泄密查缺：仅返回指定评委在目标盲评包中已提交与缺失的 case 编号清单。

    同步比对归一化后的评委标识与非人工评委的归一化模型名，命中任一即视为同一评委；
    严禁返回任何分数、评语、证据或其他评委的存在与结果。
    """
    pid = (pack_id or "").strip()
    jid = (judge_id or "").strip()
    if not pid or not jid:
        raise ReviewLogError("查缺模式必须提供非空 pack_id 与 judge_id")
    target_keys = judge_identity_keys(jid, judge_model)
    ordered_cases = [str(c).strip() for c in case_ids if str(c).strip()]
    existing = read_reviews(log_path)
    submitted_set = {
        rec["case_id"]
        for rec in existing
        if rec.get("pack_id") == pid
        and bool(target_keys & judge_identity_keys(rec.get("judge_id"), rec.get("judge_model")))
    }
    submitted = [cid for cid in ordered_cases if cid in submitted_set]
    missing = [cid for cid in ordered_cases if cid not in submitted_set]
    return {
        "pack_id": pid,
        "judge_id": jid,
        "submitted": submitted,
        "missing": missing,
        "total_cases": len(ordered_cases),
    }


def _find_latest_match(
    existing: list[dict],
    pack_id: str,
    case_id: str,
    target_keys: set[str],
) -> dict | None:
    latest = None
    for item in existing:
        if item["pack_id"] != pack_id or item["case_id"] != case_id:
            continue
        item_keys = judge_identity_keys(item.get("judge_id"), item.get("judge_model"))
        if not (target_keys & item_keys):
            continue
        if latest is None or str(item.get("created_at", "")) >= str(latest.get("created_at", "")):
            latest = item
    return latest


def append_review(
    log_path: str | Path | None,
    record: dict,
    reject_duplicate: bool = True,
    *,
    allow_overwrite: bool = False,
    overwrite_reason: str | None = None,
) -> dict:
    """原子追加单条评审记录；默认按 (pack_id, case_id, judge_id) 拒绝重复提交。

    仅当显式开启 allow_overwrite=True（或 reject_duplicate=False）且提供非空 overwrite_reason 时，
    才允许追加一条更正记录，并自动写入 overwrite_reason 与 supersedes_review_id 保留完整审计链。
    """
    path = Path(log_path or DEFAULT_LOG)
    rec = dict(record)
    rec.setdefault("schema_version", SCHEMA_VERSION)
    rec.setdefault("review_id", str(uuid.uuid4()))
    rec.setdefault("created_at", datetime.datetime.now().astimezone().isoformat(timespec="seconds"))
    rec["D1"] = round(float(rec["D1"]), 2)
    rec["D2"] = round(float(rec["D2"]), 2)
    rec["D3"] = round(float(rec["D3"]), 2)
    rec["total"] = round(rec["D1"] + rec["D2"] + rec["D3"], 2)

    overwrite_enabled = bool(allow_overwrite) or (not reject_duplicate)
    raw_reason = overwrite_reason if overwrite_reason is not None else rec.get("overwrite_reason")
    reason_provided = raw_reason is not None
    reason_str = raw_reason.strip() if isinstance(raw_reason, str) else ""
    rec.pop("overwrite_reason", None)
    rec.pop("supersedes_review_id", None)

    if overwrite_enabled and not reason_str:
        raise OverwriteReasonError(
            f"显式覆盖更正（pack={rec['pack_id']} case={rec['case_id']} judge={rec['judge_id']}）"
            "必须同时提供非空更正原因（overwrite_reason），已拒绝写入。"
        )
    if reason_provided and not overwrite_enabled:
        raise OverwriteReasonError(
            f"提供了更正原因（overwrite_reason）但未开启显式允许覆盖开关（allow_overwrite），已拒绝写入。"
        )

    validate_review(rec)
    rec_keys = judge_identity_keys(rec.get("judge_id"), rec.get("judge_model"))
    with file_lock(path):
        existing = read_reviews(path)
        prev = _find_latest_match(existing, rec["pack_id"], rec["case_id"], rec_keys)
        if prev is not None:
            if not overwrite_enabled:
                raise DuplicateReviewError(
                    f"该评委（{rec['judge_id']} / {rec['judge_model']}）与既有评审（{prev['judge_id']} / {prev['judge_model']}，"
                    f"原记录 {prev['review_id']}）归一化为同一评委，已提交过 pack={rec['pack_id']} case={rec['case_id']}；"
                    "正常流程一评委一案仅可提交一次，请勿换名重复提交。"
                    "若需降低主观波动，请引入其他模型家族的新评委独立盲评取均值；"
                    "仅在人工确认需纠错时由维护侧显式开启允许覆盖开关并填写更正原因。"
                )
            rec["overwrite_reason"] = reason_str
            rec["supersedes_review_id"] = prev["review_id"]
            validate_review(rec)
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
    return rec


def append_run_event(event_type: str, payload: dict, log_path: str | Path | None = None) -> dict:
    """向 leaderboard/runs_log.jsonl 追加运行生命周期审计记录（start / pack / finalize）。"""
    path = Path(log_path or DEFAULT_RUNS_LOG)
    entry = {
        "event_id": str(uuid.uuid4()),
        "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "event_type": event_type,
        **payload,
    }
    with file_lock(path):
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
    return entry
