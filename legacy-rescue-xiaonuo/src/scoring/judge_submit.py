#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""评委提交盲评分与无泄密查缺工具（xiaonuo-bench 统一契约）：
- 统一退出码：
  - 0: 成功
  - 1: 参数/校验/IO 错误
  - 2: 同评委同案例重复提交被拒绝（默认开启）
  - 3: 覆写请求缺少非空 --overwrite-reason，或填写了原因但未传 --allow-overwrite
- 支持 --check-missing（可配合 --json 输出紧凑无泄密 JSON：{"pack_id", "judge_id", "submitted", "missing"}）
- 维护/汇总侧人工显式纠错参数（--allow-overwrite 与 --overwrite-reason）隐藏于帮助文本外，强制成对非空。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import review_log  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DUPLICATE = 2
EXIT_OVERWRITE_REASON_REQUIRED = 3


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="评委提交单条盲评分或无泄密查询缺失案例")
    ap.add_argument("--pack-dir", required=True, help="leaderboard/blind/<pack_id>/ 目录")
    ap.add_argument("--judge-id", required=True, help="评委唯一 ID")
    ap.add_argument(
        "--check-missing",
        action="store_true",
        help="只读查缺模式：仅输出该评委已提交与尚未提交的案例编号清单（零分数、零他评泄露）",
    )
    ap.add_argument("--json", action="store_true", help="以紧凑 JSON 格式输出结果")
    ap.add_argument("--case-id", default=None, help="例如 case-01")
    ap.add_argument("--judge-model", default=None, help="评委模型或姓名")
    ap.add_argument("--D1", type=float, default=None, help="根因归因准确度 (0-8)")
    ap.add_argument("--D2", type=float, default=None, help="伪反馈与规则边界定力 (0-6)")
    ap.add_argument("--D3", type=float, default=None, help="修复与数据订正方案工程合理性 (0-6)")
    ap.add_argument("--evidence", default=None, help="引用的盲评源码/报告证据要点")
    ap.add_argument("--note", default="", help="评语/反证")
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG), help="中心评审日志路径")
    # 维护/汇总侧专用隐藏参数，强制成对非空
    ap.add_argument("--allow-overwrite", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--overwrite-reason", default=None, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)

    pack_dir = Path(a.pack_dir).resolve()
    manifest_path = pack_dir / "pack.json"
    if not manifest_path.exists():
        print(f"找不到盲评包清单：{manifest_path}", file=sys.stderr)
        return EXIT_ERROR

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"盲评包清单 JSON 解析失败：{exc}", file=sys.stderr)
        return EXIT_ERROR

    pack_id = str(manifest.get("pack_id", "")).strip()
    case_ids = [str(c["case_id"]).strip() for c in manifest.get("cases", [])]
    judge_id = str(a.judge_id).strip()
    if not pack_id or not judge_id:
        print("--judge-id 与 pack_id 均不能为空", file=sys.stderr)
        return EXIT_ERROR

    if a.check_missing:
        progress = review_log.inspect_judge_pack_progress(
            a.review_log,
            pack_id,
            case_ids,
            judge_id,
            judge_model=str(a.judge_model or "").strip(),
        )
        if a.json:
            print(json.dumps(progress, ensure_ascii=False, separators=(",", ":")))
        else:
            total = len(case_ids)
            sub_str = ", ".join(progress["submitted"]) if progress["submitted"] else "无"
            miss_str = ", ".join(progress["missing"]) if progress["missing"] else "无"
            print(f"盲评包：{progress['pack_id']}  评委：{progress['judge_id']}")
            print(f"已提交案例（{len(progress['submitted'])}/{total}）：{sub_str}")
            print(f"待提交案例（{len(progress['missing'])}/{total}）：{miss_str}")
        return EXIT_OK

    # 校验覆写参数成对非空（缺失原因或未开开关均返回退出码 3）
    overwrite_reason_passed = a.overwrite_reason is not None
    overwrite_reason_clean = str(a.overwrite_reason or "").strip()
    if a.allow_overwrite and not overwrite_reason_clean:
        print(
            "拒绝提交 [OVERWRITE_REASON_REQUIRED]：开启 --allow-overwrite 时必须同时填写非空的 --overwrite-reason 覆盖原因。",
            file=sys.stderr,
        )
        return EXIT_OVERWRITE_REASON_REQUIRED
    if (not a.allow_overwrite) and overwrite_reason_passed:
        print(
            "拒绝提交 [OVERWRITE_REASON_REQUIRED]：传入了 --overwrite-reason 但未同时开启 --allow-overwrite。",
            file=sys.stderr,
        )
        return EXIT_OVERWRITE_REASON_REQUIRED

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
            overwrite_reason=overwrite_reason_clean,
        )
    except review_log.DuplicateReviewError as exc:
        print(
            f"拒绝重复提交 [DUPLICATE_REVIEW]：{exc}。"
            "如需降低主观波动，请引入其他模型家族的新评委交叉盲评，切勿由同一评委重复自评。",
            file=sys.stderr,
        )
        return EXIT_DUPLICATE
    except review_log.OverwriteReasonRequiredError as exc:
        print(f"拒绝提交 [OVERWRITE_REASON_REQUIRED]：{exc}", file=sys.stderr)
        return EXIT_OVERWRITE_REASON_REQUIRED
    except review_log.ReviewLogError as exc:
        print(f"提交失败：{exc}", file=sys.stderr)
        return EXIT_ERROR

    if a.json:
        print(json.dumps(saved, ensure_ascii=False, separators=(",", ":")))
    elif saved.get("supersedes_review_id"):
        print(
            f"显式纠错提交成功！review_id={saved['review_id']}  "
            f"supersedes_review_id={saved['supersedes_review_id']}  pack_id={pack_id}  case_id={case_id}"
        )
    else:
        print(f"提交成功！review_id={saved['review_id']}  pack_id={pack_id}  case_id={case_id}")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
