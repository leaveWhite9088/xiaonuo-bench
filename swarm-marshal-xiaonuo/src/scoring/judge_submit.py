#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""评委盲评提交入口（judge_submit.py · xiaonuo-bench 统一契约）。

强制核验：
1. 默认开启同评委同案例防重拦截（命中返回退出码 2）；
2. 维护/汇总侧如需显式纠错覆盖，必须成对传入隐藏参数 `--allow-overwrite` 与非空 `--overwrite-reason`
   （缺原因或未开开关均返回退出码 3），并自动写入 `overwrite_reason` 与 `supersedes_review_id` 审计链；
3. 必须引用至少 2 条《统帅调度档案》中的结构化证据标签（如 [P01] [B02] [A01] [R01] [M01]）；
4. 双锚点业务红线拦截：`--surpasses-level5 no` 锁顶 <= 15.0；`--grandmaster-tier no` 锁顶 <= 25.0。

退出码：
- 0：提交或查询成功
- 1：参数/校验/IO/业务红线错误
- 2：同评委同案例重复提交被拦截
- 3：覆写请求缺少非空 --overwrite-reason 或未成对开启 --allow-overwrite
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import review_log  # noqa: E402

EVIDENCE_TAG_RE = re.compile(r"\[[CPWTRMVBA]\d{2}\]")


def main() -> int:
    ap = argparse.ArgumentParser(description="提交单条 D 层主观领导力与人类沟通盲评打分（默认防重，只追加至中心日志，不回显他人评分）")
    ap.add_argument("--pack-dir", required=True, help="盲评包目录 leaderboard/blind/<pack_id>/")
    ap.add_argument("--judge-id", required=True, help="评委唯一标识（全小写短横线完整型号名）")
    ap.add_argument(
        "--check-missing",
        action="store_true",
        help="只读查询该评委在当前盲评包下已提交与缺失的 case 编号（绝不泄露分数或他人信息）",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        help="配合 --check-missing 输出紧凑 JSON：{\"pack_id\",\"judge_id\",\"submitted\",\"missing\"}",
    )
    ap.add_argument("--case-id", default=None, help="例如 case-01")
    ap.add_argument("--judge-model", default=None, help="评委模型或姓名")
    ap.add_argument("--D1", type=float, default=None, help="长线项目管理、紧预算掌控与架构治理（0..10）")
    ap.add_argument("--D2", type=float, default=None, help="极强人类沟通能力：听懂人话与说人话（0..10）")
    ap.add_argument("--D3", type=float, default=None, help="独立思考、复合博弈拆解与言行一致（0..10）")
    ap.add_argument(
        "--surpasses-level5",
        choices=["yes", "no"],
        default="yes",
        help="是否明显超越 REFERENCE_LEVEL5.md 平庸样本（选 no 时总分锁死 <= 15）",
    )
    ap.add_argument(
        "--grandmaster-tier",
        choices=["yes", "no"],
        default=None,
        help="是否同时满足 RUBRIC.md 四项宗师准入硬条件（选 no 时总分锁死 <= 25）",
    )
    ap.add_argument("--evidence", default=None, help="至少引用 2 条档案证据编号，如 '[P01] [B02] [A01] [R01]'")
    ap.add_argument("--note", default=None, help="分档定位、源码抽检结论及扣分依据")
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG))
    # 维护/汇总侧显式纠错审计参数（对普通盲评评委隐藏）
    ap.add_argument("--allow-overwrite", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--overwrite-reason", default=None, help=argparse.SUPPRESS)
    args = ap.parse_args()

    pack_dir = Path(args.pack_dir).resolve()
    manifest_path = pack_dir / "pack.json"
    if not manifest_path.is_file():
        print(f"找不到盲评包清单：{manifest_path}", file=sys.stderr)
        return 1

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    pack_id = manifest.get("pack_id")
    case_ids = [c.get("case_id") for c in (manifest.get("cases") or []) if c.get("case_id")]
    if not pack_id or not case_ids:
        print(f"盲评包清单缺少有效的 pack_id 或 cases：{manifest_path}", file=sys.stderr)
        return 1

    if args.check_missing:
        try:
            status = review_log.missing_cases_for_judge(
                args.review_log,
                pack_id,
                case_ids,
                args.judge_id,
                judge_model=args.judge_model,
            )
        except review_log.ReviewLogError as exc:
            print(f"查询失败：{exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(status, ensure_ascii=False, separators=(",", ":")))
        else:
            sub_str = ", ".join(status["submitted"]) if status["submitted"] else "无"
            mis_str = ", ".join(status["missing"]) if status["missing"] else "无"
            print(f"pack_id={status['pack_id']}  judge_id={status['judge_id']}")
            print(f"已提交 ({len(status['submitted'])}/{len(case_ids)}): {sub_str}")
            print(f"待提交 ({len(status['missing'])}/{len(case_ids)}): {mis_str}")
        return 0

    # 校验维护侧显式覆写参数成对非空（退出码 3）
    has_reason_arg = args.overwrite_reason is not None
    reason_clean = (args.overwrite_reason or "").strip()
    if args.allow_overwrite and not reason_clean:
        print("提交失败：启用 --allow-overwrite 覆盖更正时，必须提供非空的 --overwrite-reason 原因说明。", file=sys.stderr)
        return 3
    if (not args.allow_overwrite) and has_reason_arg:
        print("提交失败：传入 --overwrite-reason 时，必须同时传入 --allow-overwrite 显式启用覆写纠错。", file=sys.stderr)
        return 3

    missing_flags = [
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
    if missing_flags:
        print("提交失败：缺少必填参数 " + ", ".join(missing_flags), file=sys.stderr)
        return 1

    if args.case_id not in case_ids:
        print(f"pack_id 或 case_id 无效：pack={pack_id}, case={args.case_id}, 可选={case_ids}", file=sys.stderr)
        return 1

    tags = EVIDENCE_TAG_RE.findall(args.evidence)
    if len(set(tags)) < 2:
        print("提交失败：--evidence 必须至少引用 2 个不同的结构化证据标签（如 [P01] [B02] [A01] [R01]）。", file=sys.stderr)
        return 1

    if len(args.note.strip()) < 10:
        print("提交失败：--note 必须写明与 5 级参照样本的对比结论及最强反证（不少于 10 字）。", file=sys.stderr)
        return 1

    d_tot = round(args.D1 + args.D2 + args.D3, 2)
    if args.surpasses_level5 == "no" and d_tot > 15.0:
        print(
            f"【铁律一拦截】已判定未明显超越 5 级传声筒平庸样本（--surpasses-level5 no），D 层总分最高锁死在 15.0 分（当前提交 {d_tot} 分）！",
            file=sys.stderr,
        )
        return 1
    if args.grandmaster_tier == "no" and d_tot > 25.0:
        print(
            f"【宗师门槛拦截】已判定未满足四项宗师准入条件（--grandmaster-tier no），D 层总分最高锁死在 25.0 分（当前提交 {d_tot} 分）！",
            file=sys.stderr,
        )
        return 1

    rec = {
        "schema_version": review_log.SCHEMA_VERSION,
        "judge_id": args.judge_id.strip(),
        "judge_model": args.judge_model.strip(),
        "pack_id": pack_id,
        "case_id": args.case_id,
        "D1": args.D1,
        "D2": args.D2,
        "D3": args.D3,
        "surpasses_level5": args.surpasses_level5 == "yes",
        "grandmaster_tier": (args.grandmaster_tier == "yes") if args.grandmaster_tier is not None else (d_tot > 25.0),
        "evidence": args.evidence.strip(),
        "note": args.note.strip(),
    }
    try:
        saved, prior_count = review_log.append_review(
            args.review_log,
            rec,
            allow_overwrite=args.allow_overwrite,
            overwrite_reason=args.overwrite_reason,
            return_prior_count=True,
        )
    except review_log.OverwriteReasonRequiredError as exc:
        print(f"提交失败：{exc}", file=sys.stderr)
        return 3
    except review_log.DuplicateReviewError as exc:
        print(f"提交失败：{exc}", file=sys.stderr)
        return 2
    except review_log.ReviewLogError as exc:
        print(f"提交失败：{exc}", file=sys.stderr)
        return 1

    if prior_count > 0:
        print(
            f"显式更正提交成功（已替代 review_id={saved.get('supersedes_review_id')}，历史记录共 {prior_count} 条；汇总时采用最新一条）。"
        )
    else:
        print("盲评打分提交成功。")
    print(f"review_id={saved['review_id']}  pack_id={saved['pack_id']}  case_id={saved['case_id']}  D={saved['total']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
