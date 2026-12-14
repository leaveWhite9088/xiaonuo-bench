#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""评委提交单条 D 层盲评打分与无泄密查缺工具（judge_submit.py）。

原则：
1. 默认一案一评防重：按 (pack_id, case_id, judge_id) 作为唯一键，默认拒绝同一评委重复提交（退出码 2）；
2. 仅人工显式纠错放行：仅当维护/汇总侧同时显式传入 --allow-overwrite 与非空 --overwrite-reason 时，
   才追加一条带 overwrite_reason 与 supersedes_review_id 追溯字段的更正记录（只开开关不写原因退出码 3）；
3. 补交前无泄密查缺：--check-missing 只输出指定评委在当前盲评包内已提交和未提交的 case_id 清单，
   严禁输出任何分数、评语或其他评委的存在与结果。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import review_log  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DUPLICATE = 2
EXIT_OVERWRITE_REASON_REQUIRED = 3


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="提交匿名盲评包 D1/D2/D3 得分，或执行无泄密查缺")
    ap.add_argument("--pack-dir", required=True, help="盲评包目录 leaderboard/blind/<pack_id>/")
    ap.add_argument("--judge-id", required=True, help="评委唯一 ID")
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG), help="中心评审日志路径")
    ap.add_argument(
        "--check-missing",
        action="store_true",
        help="只读查缺模式：仅输出该评委在当前盲评包内已提交和未提交的案例编号清单（零分数、零他评泄露）",
    )
    ap.add_argument("--json", action="store_true", help="配合 --check-missing 输出紧凑 JSON 清单")
    ap.add_argument("--case-id", default=None, help="包内案例编号，如 case-01")
    ap.add_argument("--judge-model", default=None, help="评委模型或姓名标识")
    ap.add_argument("--D1", type=float, default=None, help="D1 算法降维与缓存/锁粒度设计 (0-11)")
    ap.add_argument("--D2", type=float, default=None, help="D2 纵深安全防御体系化 (0-10)")
    ap.add_argument("--D3", type=float, default=None, help="D3 补丁外科手术品味与诚实度 (0-9)")
    ap.add_argument("--evidence", default=None, help="必填：C1-C5 诚实度核验结论 + 对照 5 级样本的具体 diff/源码定位证据")
    ap.add_argument("--note", default=None, help="必填：指出该作品的最强反证与核心工程短板")
    ap.add_argument(
        "--allow-overwrite",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    ap.add_argument(
        "--overwrite-reason",
        default=None,
        help=argparse.SUPPRESS,
    )
    args = ap.parse_args(argv)

    pack_dir = Path(args.pack_dir).resolve()
    manifest_path = pack_dir / "pack.json"
    if not manifest_path.is_file():
        print(f"找不到盲评包清单：{manifest_path}")
        return EXIT_ERROR

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"盲评包清单解析失败：{e}")
        return EXIT_ERROR

    pack_id = manifest.get("pack_id")
    case_ids = [c.get("case_id") for c in (manifest.get("cases") or []) if c.get("case_id")]
    if not pack_id or not case_ids:
        print(f"盲评包清单缺少有效 pack_id 或 cases：{manifest_path}")
        return EXIT_ERROR

    judge_id = args.judge_id.strip()
    if not judge_id:
        print("--judge-id 不能为空。")
        return EXIT_ERROR

    if args.check_missing:
        try:
            status = review_log.list_judge_case_status(
                args.review_log,
                pack_id=pack_id,
                case_ids=case_ids,
                judge_id=judge_id,
                judge_model=args.judge_model.strip() if args.judge_model else None,
            )
        except review_log.ReviewLogError as e:
            print("查缺失败：" + str(e))
            return EXIT_ERROR
        if args.json:
            print(json.dumps(status, ensure_ascii=False))
        else:
            sub_str = ", ".join(status["submitted"]) if status["submitted"] else "(无)"
            mis_str = ", ".join(status["missing"]) if status["missing"] else "(无)"
            print(f"pack_id={status['pack_id']}  judge_id={status['judge_id']}")
            print(f"submitted={sub_str}")
            print(f"missing={mis_str}")
        return EXIT_OK

    # 正常提交或显式纠错模式的参数完整性校验
    missing_flags = []
    if not args.case_id:
        missing_flags.append("--case-id")
    if not args.judge_model or not args.judge_model.strip():
        missing_flags.append("--judge-model")
    if args.D1 is None:
        missing_flags.append("--D1")
    if args.D2 is None:
        missing_flags.append("--D2")
    if args.D3 is None:
        missing_flags.append("--D3")
    if args.evidence is None:
        missing_flags.append("--evidence")
    if args.note is None:
        missing_flags.append("--note")
    if missing_flags:
        print("提交失败：缺少必填参数 " + ", ".join(missing_flags))
        return EXIT_ERROR

    if args.case_id not in case_ids:
        print(f"pack_id 或 case_id 无效：pack={pack_id} case={args.case_id}")
        print("可用 case：" + ", ".join(case_ids))
        return EXIT_ERROR

    if len(args.evidence.strip()) < 12:
        print("--evidence 过短；请列出 C1-C5 核验结果及具体源码/补丁证据。")
        return EXIT_ERROR
    if len(args.note.strip()) < 4:
        print("--note 不能为空；请写出最强反证或工程短板。")
        return EXIT_ERROR

    overwrite_reason = (args.overwrite_reason or "").strip()
    if args.allow_overwrite and not overwrite_reason:
        print("提交被拒：显式开启 --allow-overwrite 时必须同时填写非空的 --overwrite-reason 更正原因。")
        return EXIT_OVERWRITE_REASON_REQUIRED
    if args.overwrite_reason is not None and not args.allow_overwrite:
        print("提交被拒：填写了 --overwrite-reason 但未显式开启 --allow-overwrite 开关。")
        return EXIT_OVERWRITE_REASON_REQUIRED

    rec = {
        "schema_version": review_log.SCHEMA_VERSION,
        "judge_id": judge_id,
        "judge_model": args.judge_model.strip(),
        "pack_id": pack_id,
        "case_id": args.case_id,
        "D1": args.D1,
        "D2": args.D2,
        "D3": args.D3,
        "evidence": args.evidence.strip(),
        "note": args.note.strip(),
    }

    try:
        saved, prior_count = review_log.append_review(
            args.review_log,
            rec,
            allow_overwrite=bool(args.allow_overwrite),
            overwrite_reason=overwrite_reason or None,
            return_prior_count=True,
        )
    except review_log.DuplicateReviewError as e:
        print("重复提交被拒：" + str(e))
        return EXIT_DUPLICATE
    except review_log.OverwriteReasonRequiredError as e:
        print("提交被拒：" + str(e))
        return EXIT_OVERWRITE_REASON_REQUIRED
    except review_log.ReviewLogError as e:
        print("提交失败：" + str(e))
        return EXIT_ERROR

    if args.json:
        summary_out = {
            "ok": True,
            "review_id": saved["review_id"],
            "pack_id": saved["pack_id"],
            "case_id": saved["case_id"],
            "judge_id": saved["judge_id"],
            "D_total": saved["total"],
            "overwrote": prior_count > 0,
        }
        if prior_count > 0:
            summary_out["supersedes_review_id"] = saved.get("supersedes_review_id")
            summary_out["overwrite_reason"] = saved.get("overwrite_reason")
        print(json.dumps(summary_out, ensure_ascii=False))
        return EXIT_OK

    if prior_count > 0:
        print(
            f"人工纠错更正记录提交成功（已追加新记录，替代上一条 review_id={saved['supersedes_review_id']}，"
            f"历史共 {prior_count} 条旧记录保留不改；汇总出榜时实时取最新一条生效）。"
        )
        print(f"overwrite_reason={saved['overwrite_reason']}")
    else:
        print("评分提交成功。")
    print(f"review_id={saved['review_id']}  pack_id={saved['pack_id']}  case_id={saved['case_id']}  D_total={saved['total']:.2f}/30")
    print("本次提交仅追加日志，未读取或回显其他评委的评分。")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
