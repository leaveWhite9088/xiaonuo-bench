# -*- coding: utf-8 -*-
"""追加式中心评审日志 (leaderboard/reviews.jsonl) 读写、防重校验与无泄密查缺。"""
from datetime import datetime, timezone
import json
from pathlib import Path
import uuid

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_LOG = ROOT / "leaderboard" / "reviews.jsonl"
SCHEMA_VERSION = "1.0"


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


def _norm_key(pack_id: str, case_id: str, judge_id: str) -> tuple[str, str, str]:
    return (str(pack_id).strip(), str(case_id).strip(), str(judge_id).strip())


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
) -> dict | None:
    target = _norm_key(pack_id, case_id, judge_id)
    latest: dict | None = None
    for ex in read_reviews(log_path):
        if _norm_key(ex.get("pack_id", ""), ex.get("case_id", ""), ex.get("judge_id", "")) == target:
            latest = ex
    return latest


def inspect_judge_pack_progress(
    log_path: str | Path,
    pack_id: str,
    case_ids: list[str],
    judge_id: str,
) -> dict:
    """无泄密查缺：仅返回指定评委在目标盲评包中的已提交与未提交 case_id 清单。"""
    norm_pack = str(pack_id).strip()
    norm_judge = str(judge_id).strip()
    seen_cases: set[str] = set()
    for row in read_reviews(log_path):
        if str(row.get("pack_id", "")).strip() == norm_pack and str(row.get("judge_id", "")).strip() == norm_judge:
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

    pack_id, case_id, judge_id = _norm_key(
        rec.get("pack_id", ""),
        rec.get("case_id", ""),
        rec.get("judge_id", ""),
    )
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

    latest_existing = find_latest_review(p, pack_id, case_id, judge_id)
    if latest_existing is not None and not overwrite_enabled:
        prev_id = str(latest_existing.get("review_id", ""))
        raise DuplicateReviewError(
            f"评委 {judge_id} 已对 {pack_id}/{case_id} 提交过评分（review_id={prev_id}）；"
            "正常流程一评委一案仅可提交一次，默认拒绝重复评分",
            existing_review_id=prev_id,
        )

    saved = {
        "schema_version": SCHEMA_VERSION,
        "review_id": f"rev_{uuid.uuid4().hex[:10]}",
        "submitted_at": _now_iso(),
        "judge_id": judge_id,
        "judge_model": str(rec["judge_model"]).strip(),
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
