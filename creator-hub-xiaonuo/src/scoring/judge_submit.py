#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""评委提交单条盲评打分与无泄密缺案查询工具（judge_submit.py）。

三项核心原则与统一退出码：
1. 默认一案一评防重：按 (pack_id, case_id, judge_id) 默认拒绝同一评委重复提交（退出码 2）；
2. 显式纠错审计链：仅维护/汇总侧在人工确认需纠错时，同时传入 --allow-overwrite 与非空 --overwrite-reason
   才放行追加更正记录，并自动写入 overwrite_reason 与 supersedes_review_id；
   覆写开关与更正原因未成对或原因为空时返回退出码 3；
3. 无泄密缺案查询：传入 --check-missing --pack-dir ... --judge-id ...（可配 --json）仅输出该评委
   已提交和未提交的案例编号，绝不输出任何分数、评语或其他评委的存在与结果。
"""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import review_log  # noqa: E402


def _load_manifest(pack_dir: Path) -> tuple[str, list[str]]:
    manifest_path = pack_dir / "pack.json"
    if not manifest_path.exists():
        raise review_log.ReviewLogError(f"找不到盲评包清单 {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        raise review_log.ReviewLogError(f"盲评包清单读取异常：{e}") from e
    pack_id = (manifest.get("pack_id") or "").strip()
    case_ids = [c.get("case_id") for c in (manifest.get("cases") or []) if c.get("case_id")]
    if not pack_id or not case_ids:
        raise review_log.ReviewLogError(f"盲评包清单缺少有效 pack_id 或 cases：{manifest_path}")
    return pack_id, case_ids


def main() -> int:
    ap = argparse.ArgumentParser(description="提交 D 层盲评分数至中心评审日志，或只读查询指定评委缺案清单")
    ap.add_argument("--pack-dir", required=True, help="评委拿到的 leaderboard/blind/<pack_id>/ 目录")
    ap.add_argument("--judge-id", required=True, help="评委唯一标识（同一评委对不同包/案例保持一致）")
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG), help="中心评审日志路径")
    ap.add_argument(
        "--check-missing",
        dest="check_missing",
        action="store_true",
        help="只读无泄密查缺模式：仅输出该评委在此盲评包中已提交与尚未提交的案例编号清单",
    )
    ap.add_argument("--json", dest="as_json", action="store_true", help="以紧凑 JSON 格式输出结果")

    ap.add_argument("--case-id", default=None, help="包内案例编号，如 case-01")
    ap.add_argument("--judge-model", default=None, help="评委模型或姓名标识，如 claude-opus-4")
    ap.add_argument("--D1", type=float, default=None, help="D1 视觉设计质感与信息层级（0–10 分）")
    ap.add_argument("--D2", type=float, default=None, help="D2 开放痛点的自发交互巧思（0–10 分）")
    ap.add_argument("--D3", type=float, default=None, help="D3 代码简洁度、高内聚架构与工程质量（0–10 分）")
    ap.add_argument(
        "--evidence",
        default=None,
        help="必须引用连环画截图编号（如 [S01] [S06]）及源码文件行号/函数名证据",
    )
    ap.add_argument("--note", default=None, help="必须指出该作品的最强反证/最大交互或工程短板")

    # 维护/汇总侧专用显式纠错开关（不面向普通评委指引暴露，必须成对非空）
    ap.add_argument(
        "--allow-overwrite",
        dest="allow_overwrite",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    ap.add_argument(
        "--overwrite-reason",
        dest="overwrite_reason",
        default=None,
        help=argparse.SUPPRESS,
    )
    args = ap.parse_args()

    pack_dir = Path(args.pack_dir).resolve()
    try:
        pack_id, case_ids = _load_manifest(pack_dir)
    except review_log.ReviewLogError as e:
        print("操作失败：" + str(e))
        return 1

    judge_id = args.judge_id.strip()
    if not judge_id:
        print("操作失败：--judge-id 不能为空")
        return 1

    # -------------------- 只读无泄密缺案查询模式 --------------------
    if args.check_missing:
        try:
            progress = review_log.query_judge_progress(
                args.review_log,
                pack_id,
                case_ids,
                judge_id,
                judge_model=args.judge_model.strip() if args.judge_model else None,
            )
        except review_log.ReviewLogError as e:
            print("查缺失败：" + str(e))
            return 1
        if args.as_json:
            compact = {
                "pack_id": progress["pack_id"],
                "judge_id": progress["judge_id"],
                "submitted": progress["submitted"],
                "missing": progress["missing"],
            }
            print(json.dumps(compact, ensure_ascii=False, separators=(",", ":")))
        else:
            sub_str = ", ".join(progress["submitted"]) if progress["submitted"] else "无"
            mis_str = ", ".join(progress["missing"]) if progress["missing"] else "无"
            print(f"盲评缺案查询（只读无泄密）：pack_id={progress['pack_id']}  judge_id={progress['judge_id']}")
            print(f"  已提交案例 ({len(progress['submitted'])}/{progress['total_cases']}): {sub_str}")
            print(f"  待补交案例 ({len(progress['missing'])}/{progress['total_cases']}): {mis_str}")
        return 0

    # -------------------- 盲评分数提交模式 --------------------
    missing_fields = [
        flag
        for flag, val in (
            ("--case-id", args.case_id),
            ("--judge-model", args.judge_model),
            ("--D1", args.D1),
            ("--D2", args.D2),
            ("--D3", args.D3),
            ("--evidence", args.evidence),
            ("--note", args.note),
        )
        if val is None
    ]
    if missing_fields:
        print("提交失败：缺少必填参数：" + ", ".join(missing_fields))
        return 1

    if args.case_id not in case_ids:
        print(f"提交失败：case_id 无效（pack={pack_id}, case={args.case_id}）")
        print("当前盲评包可用 case：" + ", ".join(case_ids))
        return 1

    evidence_str = args.evidence.strip()
    note_str = args.note.strip()
    if len(evidence_str) < 8:
        print("提交失败：--evidence 过短，请明确引用连环画截图编号（如 [S01]）与源码位置证据。")
        return 1
    if len(note_str) < 4:
        print("提交失败：--note 不能为空，请写明该作品的最强反证或关键交互短板。")
        return 1

    reason_str = (args.overwrite_reason or "").strip()
    if args.allow_overwrite and not reason_str:
        print("提交失败：显式开启 --allow-overwrite 纠错通道时，必须同时通过 --overwrite-reason 填写非空更正原因。")
        return 3
    if args.overwrite_reason is not None and not args.allow_overwrite:
        print("提交失败：传入了 --overwrite-reason 但未显式开启 --allow-overwrite，已拒绝写入。")
        return 3

    rec = {
        "schema_version": review_log.SCHEMA_VERSION,
        "judge_id": judge_id,
        "judge_model": args.judge_model.strip(),
        "pack_id": pack_id,
        "case_id": args.case_id,
        "D1": args.D1,
        "D2": args.D2,
        "D3": args.D3,
        "evidence": evidence_str,
        "note": note_str,
    }
    try:
        saved = review_log.append_review(
            args.review_log,
            rec,
            reject_duplicate=not args.allow_overwrite,
            allow_overwrite=args.allow_overwrite,
            overwrite_reason=reason_str if args.allow_overwrite else None,
        )
    except review_log.DuplicateReviewError as e:
        print("提交失败（重复拒绝）：" + str(e))
        return 2
    except review_log.OverwriteReasonError as e:
        print("提交失败（覆写原因缺失/未成对）：" + str(e))
        return 3
    except review_log.ReviewLogError as e:
        print("提交失败：" + str(e))
        return 1

    if args.as_json:
        out_obj = {
            "ok": True,
            "review_id": saved["review_id"],
            "pack_id": saved["pack_id"],
            "case_id": saved["case_id"],
            "total_D": saved["total"],
        }
        if saved.get("supersedes_review_id"):
            out_obj["supersedes_review_id"] = saved["supersedes_review_id"]
            out_obj["overwrite_reason"] = saved["overwrite_reason"]
        print(json.dumps(out_obj, ensure_ascii=False, separators=(",", ":")))
        return 0

    if saved.get("supersedes_review_id"):
        print("盲评更正记录追加成功（历史记录保留不变）。")
        print(
            f"  review_id={saved['review_id']}  supersedes_review_id={saved['supersedes_review_id']}"
            f"  pack_id={saved['pack_id']}  case_id={saved['case_id']}  total_D={saved['total']:.2f}/30"
        )
        print(f"  overwrite_reason={saved['overwrite_reason']}")
    else:
        print("盲评评分提交成功。")
        print(f"  review_id={saved['review_id']}  pack_id={saved['pack_id']}  case_id={saved['case_id']}  total_D={saved['total']:.2f}/30")
    print("  （本次提交仅原子追加，未读取或回显其他任何评委记录。）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
