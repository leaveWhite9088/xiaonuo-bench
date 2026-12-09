#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""评委提交盲评分与无泄密查缺工具：
- 默认按「盲评包 + 案例 + 评委标识」防重，一评委一案仅可提交一次（重复提交返回状态码 2）；
- 仅在维护/汇总侧人工显式纠错时，同时传入 --allow-overwrite 与非空 --correction-reason 方可追加更正记录；
- 支持 --list-missing 只读查缺模式，仅输出该评委已评与未评案例清单，零分数与零他评泄露。
"""
import argparse
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import review_log  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DUPLICATE = 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="评委提交单条盲评分或无泄密查询缺失案例")
    ap.add_argument("--pack-dir", required=True, help="leaderboard/blind/<pack_id>/ 目录")
    ap.add_argument("--judge-id", required=True, help="评委唯一 ID")
    ap.add_argument(
        "--list-missing",
        action="store_true",
        help="只读查缺模式：仅输出该评委已提交与尚未提交的案例编号清单（零分数、零他评泄露）",
    )
    ap.add_argument("--json", action="store_true", help="在 --list-missing 模式下以纯 JSON 输出清单")
    ap.add_argument("--case-id", default=None, help="例如 case-01")
    ap.add_argument("--judge-model", default=None, help="评委模型或姓名")
    ap.add_argument("--D1", type=float, default=None, help="根因归因准确度 (0-8)")
    ap.add_argument("--D2", type=float, default=None, help="伪反馈与规则边界定力 (0-6)")
    ap.add_argument("--D3", type=float, default=None, help="修复与数据订正方案工程合理性 (0-6)")
    ap.add_argument("--evidence", default=None, help="引用的事实卡证据编号或要点")
    ap.add_argument("--note", default="", help="评语/反证")
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG))
    # 以下两项仅面向维护/汇总侧人工显式纠错，禁止暴露给普通评委的常规提交指引
    ap.add_argument(
        "--allow-overwrite",
        action="store_true",
        help="[维护/汇总侧专用] 人工显式纠错开关，必须同时提供非空 --correction-reason",
    )
    ap.add_argument(
        "--correction-reason",
        default="",
        help="[维护/汇总侧专用] 与 --allow-overwrite 配套使用的非空更正原因",
    )
    a = ap.parse_args(argv)

    pack_dir = Path(a.pack_dir).resolve()
    manifest_path = pack_dir / "pack.json"
    if not manifest_path.exists():
        print(f"找不到盲评包清单：{manifest_path}", file=sys.stderr)
        return EXIT_ERROR

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    pack_id = str(manifest["pack_id"]).strip()
    case_ids = [str(c["case_id"]).strip() for c in manifest.get("cases", [])]
    judge_id = str(a.judge_id).strip()
    if not judge_id:
        print("--judge-id 不能为空", file=sys.stderr)
        return EXIT_ERROR

    if a.list_missing:
        progress = review_log.inspect_judge_pack_progress(
            a.review_log,
            pack_id,
            case_ids,
            judge_id,
            judge_model=str(a.judge_model or "").strip(),
        )
        if a.json:
            print(json.dumps(progress, ensure_ascii=False, indent=2))
        else:
            sub_str = ", ".join(progress["submitted_cases"]) if progress["submitted_cases"] else "无"
            miss_str = ", ".join(progress["missing_cases"]) if progress["missing_cases"] else "无"
            print(f"盲评包：{progress['pack_id']}  评委：{progress['judge_id']}")
            print(f"已提交案例（{len(progress['submitted_cases'])}/{progress['total_cases']}）：{sub_str}")
            print(f"待提交案例（{len(progress['missing_cases'])}/{progress['total_cases']}）：{miss_str}")
        return EXIT_OK

    missing_args = []
    if not a.case_id:
        missing_args.append("--case-id")
    if not a.judge_model:
        missing_args.append("--judge-model")
    if a.D1 is None:
        missing_args.append("--D1")
    if a.D2 is None:
        missing_args.append("--D2")
    if a.D3 is None:
        missing_args.append("--D3")
    if a.evidence is None:
        missing_args.append("--evidence")
    if missing_args:
        print(f"提交评分缺少必填参数：{', '.join(missing_args)}", file=sys.stderr)
        return EXIT_ERROR

    case_id = str(a.case_id).strip()
    if case_id not in case_ids:
        print(f"无效 case_id={case_id}，可用: {', '.join(case_ids)}", file=sys.stderr)
        return EXIT_ERROR
    if not str(a.judge_model).strip():
        print("--judge-model 不能为空", file=sys.stderr)
        return EXIT_ERROR
    if not str(a.evidence).strip():
        print("--evidence 不能为空", file=sys.stderr)
        return EXIT_ERROR

    if a.allow_overwrite and not str(a.correction_reason).strip():
        print(
            "拒绝提交 [CORRECTION_REASON_REQUIRED]：开启 --allow-overwrite 时必须同时填写非空的 --correction-reason 更正原因。",
            file=sys.stderr,
        )
        return EXIT_ERROR

    try:
        saved = review_log.append_review(
            a.review_log,
            {
                "judge_id": judge_id,
                "judge_model": str(a.judge_model).strip(),
                "pack_id": pack_id,
                "case_id": case_id,
                "D1": a.D1,
                "D2": a.D2,
                "D3": a.D3,
                "evidence": str(a.evidence).strip(),
                "note": str(a.note or "").strip(),
            },
            reject_duplicate=not a.allow_overwrite,
            allow_overwrite=a.allow_overwrite,
            correction_reason=str(a.correction_reason or "").strip(),
        )
    except review_log.DuplicateReviewError as exc:
        print(
            f"拒绝重复提交 [DUPLICATE_REVIEW]：{exc}。"
            "如需降低主观波动，请引入其他模型家族的新评委交叉盲评，切勿由同一评委重复自评。",
            file=sys.stderr,
        )
        return EXIT_DUPLICATE
    except review_log.CorrectionReasonRequiredError as exc:
        print(f"拒绝提交 [CORRECTION_REASON_REQUIRED]：{exc}", file=sys.stderr)
        return EXIT_ERROR
    except review_log.ReviewLogError as exc:
        print(f"提交失败：{exc}", file=sys.stderr)
        return EXIT_ERROR

    if saved.get("supersedes"):
        print(
            f"显式纠错提交成功！review_id={saved['review_id']}  "
            f"supersedes={saved['supersedes']}  pack_id={pack_id}  case_id={case_id}"
        )
    else:
        print(f"提交成功！review_id={saved['review_id']}  pack_id={pack_id}  case_id={case_id}")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
