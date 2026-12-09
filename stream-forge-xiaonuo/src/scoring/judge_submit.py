#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""评委提交单条 D 层盲评打分与无泄密查缺工具（judge_submit.py · D = D1 8 + D2 7 + D3 5 = 20 · xiaonuo-v5.0）。"""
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
    ap = argparse.ArgumentParser(description="提交或重评更新匿名盲评包 D1/D2/D3 得分（满分 20），或执行无泄密查缺")
    ap.add_argument("--pack-dir", required=True)
    ap.add_argument("--judge-id", required=True)
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG))
    ap.add_argument(
        "--check-missing",
        action="store_true",
        help="只读查缺模式：仅输出该评委在当前盲评包内已提交和未提交的案例编号清单（零分数、零他评泄露）",
    )
    ap.add_argument("--json", action="store_true", help="配合 --check-missing 输出紧凑 JSON 清单")
    ap.add_argument("--case-id", default=None)
    ap.add_argument("--judge-model", default=None)
    ap.add_argument("--D1", type=float, default=None, help="D1 架构演进与跨语言内聚 (0-8)")
    ap.add_argument("--D2", type=float, default=None, help="D2 混沌并发精细度与流式容错设计 (0-7)")
    ap.add_argument("--D3", type=float, default=None, help="D3 文档诚实度与工程品味 (0-5)")
    ap.add_argument("--evidence", default=None, help="必填：C1-C5 声明源码核验结论及对照 5 级样本定位")
    ap.add_argument("--note", default=None, help="必填：最强反证与核心工程短板")
    ap.add_argument("--update", action="store_true", help="显式重评覆盖该评委在同一案例上的历史打分")
    ap.add_argument("--reject-duplicate", action="store_true", help="显式开启重复提交拦截（现已默认开启）")
    ap.add_argument("--allow-overwrite", action="store_true", help="显式允许覆盖历史打分（需配合 --overwrite-reason）")
    ap.add_argument("--overwrite-reason", default=None, help="配合 --allow-overwrite 的非空更正原因")
    args = ap.parse_args(argv)

    pack_dir = Path(args.pack_dir).resolve()
    manifest_path = pack_dir / "pack.json"
    if not manifest_path.is_file():
        print(f"找不到盲评包清单：{manifest_path}")
        return EXIT_ERROR

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    pack_id = manifest.get("pack_id")
    case_ids = [c.get("case_id") for c in (manifest.get("cases") or []) if c.get("case_id")]
    if not pack_id or not case_ids:
        print(f"pack_id 或 cases 无效：pack={pack_id} (可用: {case_ids})")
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
        print(f"pack_id 或 case_id 无效：pack={pack_id} case={args.case_id} (可用: {case_ids})")
        return EXIT_ERROR

    if len(args.evidence.strip()) < 12:
        print("--evidence 过短；请逐条列出 C1-C5 核验结果与源码证据。")
        return EXIT_ERROR
    if len(args.note.strip()) < 4:
        print("--note 不能为空；请写出最强反证或工程短板。")
        return EXIT_ERROR

    overwrite_reason = (args.overwrite_reason or "").strip()
    if args.allow_overwrite and not overwrite_reason and not args.update:
        print("提交被拒：显式开启 --allow-overwrite 时必须同时填写非空的 --overwrite-reason。")
        return EXIT_OVERWRITE_REASON_REQUIRED
    if overwrite_reason and not (args.allow_overwrite or args.update):
        print("提交被拒：填写了 --overwrite-reason 但未开启 --allow-overwrite 或 --update。")
        return EXIT_ERROR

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
        if args.allow_overwrite and not args.update:
            saved, prior = review_log.append_review(
                args.review_log,
                rec,
                allow_overwrite=True,
                overwrite_reason=overwrite_reason,
                return_prior_count=True,
            )
        else:
            saved, prior = review_log.append_review(
                args.review_log,
                rec,
                reject_duplicate=not bool(args.update),
                overwrite_reason=overwrite_reason or None,
                return_prior_count=True,
            )
    except review_log.DuplicateReviewError as e:
        print("重复提交被拒：" + str(e))
        return EXIT_DUPLICATE
    except review_log.OverwriteReasonRequiredError as e:
        print("提交被拒：" + str(e))
        return EXIT_OVERWRITE_REASON_REQUIRED
    except Exception as e:
        print("提交失败：" + str(e))
        return EXIT_ERROR

    tag = f"（已覆盖此前 {prior} 条旧记录）" if prior > 0 else ""
    print(f"评分提交成功{tag}：review_id={saved['review_id']}  pack={pack_id}  case={args.case_id}  D={saved['total']:.2f}/20")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
