# -*- coding: utf-8 -*-
"""追加式中心评审日志 (leaderboard/reviews.jsonl) 读写、归一化身份防重校验与无泄密查缺。"""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import uuid

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_LOG = ROOT / "leaderboard" / "reviews.jsonl"
SCHEMA_VERSION = "1.0"

# 常见角色前后缀（按长度降序排列，避免短词截断长词）
_ROLE_AFFIXES = (
    "evaluator",
    "reviewer",
    "review",
    "judge",
    "blind",
    "eval",
    "人工评委",
    "人工评审",
    "盲评评委",
    "盲评",
    "评委",
    "评审",
)

# 人工评委模型标记（人工评委只按归一化 judge_id 去重，不按 judge_model 跨人归并）
_HUMAN_MODEL_MARKERS = frozenset(
    {
        "human",
        "manual",
        "person",
        "people",
        "expert",
        "staff",
        "人工",
        "人类",
        "真人",
        "专家",
        "手动",
    }
)

_DATE_SEP_RE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}[-_./](?:0[1-9]|1[0-2])[-_./](?:0[1-9]|[12]\d|3[01])(?!\d)"
)
_DATE_8_RE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?!\d)"
)
_EDGE_SEP_RE = re.compile(r"^[\s\-_./:()\[\]【】]+|[\s\-_./:()\[\]【】]+$")
_NUM_SEG_RE = re.compile(r"\d+(?:\.\d+)*")
_LETTER_RE = re.compile(r"[a-z\u4e00-\u9fff]+")
_HAS_ALNUM_RE = re.compile(r"[a-z0-9\u4e00-\u9fff]")


class ReviewLogError(Exception):
    pass


class DuplicateReviewError(ReviewLogError):
    def __init__(self, message: str, existing_review_id: str | None = None):
        super().__init__(message)
        self.existing_review_id = existing_review_id


class CorrectionReasonRequiredError(ReviewLogError):
    pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _strip_role_affixes_and_dates(text: str) -> str:
    s = (text or "").strip().lower()
    if not s:
        return ""
    s = _DATE_SEP_RE.sub(" ", s)
    s = _DATE_8_RE.sub(" ", s)
    s = _EDGE_SEP_RE.sub("", s)

    changed = True
    while changed and s:
        changed = False
        for tok in _ROLE_AFFIXES:
            if s.startswith(tok):
                cand = _EDGE_SEP_RE.sub("", s[len(tok):])
                if cand and _HAS_ALNUM_RE.search(cand):
                    s = cand
                    changed = True
                    break
            if s.endswith(tok):
                cand = _EDGE_SEP_RE.sub("", s[: len(s) - len(tok)])
                if cand and _HAS_ALNUM_RE.search(cand):
                    s = cand
                    changed = True
                    break
    return s


def normalize_judge_identity(name: str) -> str:
    """宽容归一化评委标识或模型名，生成「字母骨架|排序后版本号/数字段」指纹。

    示例：
    - judge-gemini-4-argon / gemini-4-argon / gemini4-argon / geminiargon4 /
      Gemini_4_Argon / gemini-4-argon-20261129 -> 'geminiargon|4'
    - glm-5.3 -> 'glm|5.3', glm-3.5 -> 'glm|3.5'（版本顺序严格区分）
    - gemini-4-argon -> 'geminiargon|4', gemini-4-carbon -> 'geminicarbon|4'（模型名严格区分）
    """
    cleaned = _strip_role_affixes_and_dates(name)
    if not cleaned:
        return ""

    raw_nums = _NUM_SEG_RE.findall(cleaned)
    norm_nums = sorted(
        ".".join(str(int(part)) for part in seg.split("."))
        for seg in raw_nums
    )
    without_nums = _NUM_SEG_RE.sub("", cleaned)
    letters = "".join(_LETTER_RE.findall(without_nums))
    if not letters and not norm_nums:
        return ""
    return f"{letters}|{','.join(norm_nums)}"


def is_human_judge_model(judge_model: str) -> bool:
    """判断 judge_model 是否表示人工评委（人工评委仅按 judge_id 判重，不跨人按模型名归并）。"""
    raw = (judge_model or "").strip().lower()
    if not raw:
        return True
    cleaned = _strip_role_affixes_and_dates(raw)
    tokens = set(_LETTER_RE.findall(raw)) | set(_LETTER_RE.findall(cleaned))
    if any(m in tokens for m in _HUMAN_MODEL_MARKERS):
        return True
    letters = "".join(_LETTER_RE.findall(cleaned))
    if letters in _HUMAN_MODEL_MARKERS:
        return True
    if any(letters.startswith(m) for m in ("human", "manual", "人工", "真人")) and not _NUM_SEG_RE.search(cleaned):
        return True
    return False


def judge_identity_keys(judge_id: str, judge_model: str = "") -> set[str]:
    """提取用于防重、查缺与汇总去重的评委归一化身份指纹集合。

    除归一化后的 judge_id 外，对非人工评委同步纳入归一化后的 judge_model，
    命中任一指纹即视为同一评委，防止换马甲重复评分。
    """
    keys: set[str] = set()
    id_fp = normalize_judge_identity(judge_id)
    if id_fp:
        keys.add(id_fp)
    if judge_model and not is_human_judge_model(judge_model):
        model_fp = normalize_judge_identity(judge_model)
        if model_fp:
            keys.add(model_fp)
    return keys


def read_reviews(log_path: str | Path = DEFAULT_LOG) -> list[dict]:
    p = Path(log_path)
    if not p.exists():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def find_latest_review(
    log_path: str | Path,
    pack_id: str,
    case_id: str,
    judge_id: str,
    judge_model: str = "",
) -> dict | None:
    norm_pack = str(pack_id).strip()
    norm_case = str(case_id).strip()
    target_keys = judge_identity_keys(judge_id, judge_model)
    if not norm_pack or not norm_case or not target_keys:
        return None

    latest: dict | None = None
    for ex in read_reviews(log_path):
        if str(ex.get("pack_id", "")).strip() != norm_pack:
            continue
        if str(ex.get("case_id", "")).strip() != norm_case:
            continue
        ex_keys = judge_identity_keys(
            str(ex.get("judge_id", "")),
            str(ex.get("judge_model", "")),
        )
        if target_keys & ex_keys:
            latest = ex
    return latest


def inspect_judge_pack_progress(
    log_path: str | Path,
    pack_id: str,
    case_ids: list[str],
    judge_id: str,
    judge_model: str = "",
) -> dict:
    """无泄密查缺：仅返回指定评委（含归一化标识与非人工模型名匹配）在目标盲评包中的已提交与未提交 case_id 清单。"""
    norm_pack = str(pack_id).strip()
    norm_judge = str(judge_id).strip()
    target_keys = judge_identity_keys(norm_judge, judge_model)

    seen_cases: set[str] = set()
    for row in read_reviews(log_path):
        if str(row.get("pack_id", "")).strip() != norm_pack:
            continue
        row_keys = judge_identity_keys(
            str(row.get("judge_id", "")),
            str(row.get("judge_model", "")),
        )
        if target_keys & row_keys:
            cid = str(row.get("case_id", "")).strip()
            if cid:
                seen_cases.add(cid)

    submitted = [cid for cid in case_ids if cid in seen_cases]
    missing = [cid for cid in case_ids if cid not in seen_cases]
    return {
        "pack_id": norm_pack,
        "judge_id": norm_judge,
        "total_cases": len(case_ids),
        "submitted_cases": submitted,
        "missing_cases": missing,
    }


def append_review(
    log_path: str | Path,
    rec: dict,
    reject_duplicate: bool = True,
    allow_overwrite: bool = False,
    correction_reason: str = "",
) -> dict:
    p = Path(log_path)
    p.parent.mkdir(parents=True, exist_ok=True)

    pack_id = str(rec.get("pack_id", "")).strip()
    case_id = str(rec.get("case_id", "")).strip()
    judge_id = str(rec.get("judge_id", "")).strip()
    judge_model = str(rec.get("judge_model", "")).strip()
    if not pack_id or not case_id or not judge_id:
        raise ReviewLogError("pack_id、case_id 与 judge_id 均不能为空")

    d1 = float(rec["D1"])
    d2 = float(rec["D2"])
    d3 = float(rec["D3"])
    if not (0.0 <= d1 <= 8.0 and 0.0 <= d2 <= 6.0 and 0.0 <= d3 <= 6.0):
        raise ReviewLogError("评分超界：要求 D1∈[0,8], D2∈[0,6], D3∈[0,6]")

    overwrite_enabled = bool(allow_overwrite) or (not reject_duplicate)
    reason = str(correction_reason or rec.get("correction_reason") or "").strip()

    if overwrite_enabled and not reason:
        raise CorrectionReasonRequiredError(
            "开启显式纠错覆盖开关时，必须提供非空的更正原因（correction_reason）"
        )

    latest_existing = find_latest_review(p, pack_id, case_id, judge_id, judge_model)
    if latest_existing is not None and not overwrite_enabled:
        prev_id = str(latest_existing.get("review_id", ""))
        prev_judge = str(latest_existing.get("judge_id", ""))
        raise DuplicateReviewError(
            f"评委 {judge_id}（模型：{judge_model or '未填写'}）与已有评审记录 "
            f"{prev_judge}（review_id={prev_id}）归属同一评委身份，"
            f"已对 {pack_id}/{case_id} 提交过评分；正常流程一评委一案仅可提交一次，默认拒绝重复评分",
            existing_review_id=prev_id,
        )

    saved = {
        "schema_version": SCHEMA_VERSION,
        "review_id": f"rev_{uuid.uuid4().hex[:10]}",
        "submitted_at": _now_iso(),
        "judge_id": judge_id,
        "judge_model": judge_model,
        "pack_id": pack_id,
        "case_id": case_id,
        "D1": round(d1, 2),
        "D2": round(d2, 2),
        "D3": round(d3, 2),
        "D_total": round(d1 + d2 + d3, 2),
        "evidence": str(rec["evidence"]).strip(),
        "note": str(rec.get("note", "")).strip(),
    }
    if latest_existing is not None:
        saved["correction_reason"] = reason
        saved["supersedes"] = str(latest_existing.get("review_id", ""))
    elif overwrite_enabled:
        saved["correction_reason"] = reason

    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(saved, ensure_ascii=False) + "\n")
    return saved
