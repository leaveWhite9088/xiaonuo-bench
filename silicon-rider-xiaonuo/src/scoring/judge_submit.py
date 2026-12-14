#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""评委提交单条评分（xiaonuo-bench 统一命令与退出码契约）。

核心特性：
- 默认一案一评防重：同一评委重复提交同一 case 直接拒绝（退出码 2）；
- 仅维护/汇总侧显式纠错时可通过隐藏参数 --allow-overwrite --overwrite-reason "<原因>" 追加更正（缺原因或未开开关填原因一律退出码 3）；
- 支持 --check-missing [--json] 只读无泄密查询指定评委的未交案例清单（绝不返回任何分数或其他评委信息）。

统一退出码：
  0: 成功
  1: 参数/校验/IO 错误
  2: 同评委同案例重复提交被拒绝
  3: 覆写请求缺少非空 --overwrite-reason，或填写了 --overwrite-reason 但未传 --allow-overwrite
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
ROOT = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import review_log


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="盲评提交与无泄密查缺工具（默认一案一评防重）")
    ap.add_argument("--pack-dir", required=True, help="评委拿到的 leaderboard/blind/<pack_id>/ 目录")
    ap.add_argument("--judge-id", required=True, help="评委唯一 ID")
    ap.add_argument(
        "--check-missing",
        action="store_true",
        help="只读检查该评委在当前盲评包下已提交与缺失的 case 编号（绝不输出任何分数或其他评委信息）",
    )
    ap.add_argument("--json", dest="as_json", action="store_true", help="输出紧凑机器可读 JSON")
    ap.add_argument("--case-id", default=None)
    ap.add_argument("--judge-model", default=None, help="评委模型/姓名，例如 gemini-4-argon")
    ap.add_argument("--D1", type=float, default=None)
    ap.add_argument("--D2", type=float, default=None)
    ap.add_argument("--D3", type=float, default=None)
    ap.add_argument("--evidence", default=None, help="至少引用 2 条事实卡证据，例如 [E01] [F02]")
    ap.add_argument("--note", default="", help="最强反证/备注")
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG))
    ap.add_argument("--allow-overwrite", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--overwrite-reason", default="", help=argparse.SUPPRESS)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)

    pack_dir = Path(a.pack_dir).resolve()
    manifest_path = pack_dir / "pack.json"
    if not manifest_path.exists():
        manifest_path = pack_dir / "verdict.draft.json"   # 兼容旧盲评包
    if not manifest_path.exists():
        print(f"找不到盲评包清单：{pack_dir / 'pack.json'}")
        return 1
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"盲评包清单读取失败：{e}")
        return 1

    pack_id = manifest.get("pack_id")
    case_ids = [c.get("case_id") for c in (manifest.get("cases") or []) if c.get("case_id")]
    if not pack_id or not case_ids:
        print(f"盲评包清单缺少有效的 pack_id 或 cases：{manifest_path}")
        return 1

    if a.check_missing:
        try:
            status = review_log.missing_cases_for_judge(
                a.review_log, pack_id, case_ids, a.judge_id, judge_model=a.judge_model
            )
        except review_log.ReviewLogError as e:
            print("查询失败：" + str(e))
            return 1
        if a.as_json:
            compact = {
                "pack_id": status["pack_id"],
                "judge_id": status["judge_id"],
                "submitted": status["submitted"],
                "missing": status["missing"],
            }
            print(json.dumps(compact, ensure_ascii=False, separators=(",", ":")))
        else:
            sub_str = ", ".join(status["submitted"]) if status["submitted"] else "无"
            mis_str = ", ".join(status["missing"]) if status["missing"] else "无"
            print(f"pack_id={status['pack_id']}  judge_id={status['judge_id']}")
            print(f"已提交 ({len(status['submitted'])}/{status['total_cases']}): {sub_str}")
            print(f"缺失 ({len(status['missing'])}/{status['total_cases']}): {mis_str}")
        return 0

    # 强制成对校验 --allow-overwrite 与非空 --overwrite-reason（退出码 3）
    has_allow = bool(a.allow_overwrite)
    reason = (a.overwrite_reason or "").strip()
    if has_allow and not reason:
        print("提交被拒绝（覆写缺少原因）：使用 --allow-overwrite 时必须同时提供非空 --overwrite-reason。")
        return 3
    if reason and not has_allow:
        print("提交被拒绝（覆写参数不完整）：提供 --overwrite-reason 时必须同时显式开启 --allow-overwrite。")
        return 3

    missing_args = [
        flag for flag, val in (
            ("--case-id", a.case_id),
            ("--judge-model", a.judge_model),
            ("--D1", a.D1),
            ("--D2", a.D2),
            ("--D3", a.D3),
            ("--evidence", a.evidence),
        )
        if val is None
    ]
    if missing_args:
        print("提交评分缺少必填参数：" + ", ".join(missing_args))
        return 1

    if a.case_id not in case_ids:
        print(f"pack_id 或 case_id 无效：pack={pack_id} case={a.case_id}")
        print("可用 case：" + ", ".join(case_ids))
        return 1
    if not a.evidence.strip():
        print("--evidence 不能为空；请至少引用 2 条事实卡证据。")
        return 1

    rec = {
        "schema_version": review_log.SCHEMA_VERSION,
        "judge_id": a.judge_id.strip(),
        "judge_model": a.judge_model.strip(),
        "pack_id": pack_id,
        "case_id": a.case_id,
        "D1": a.D1,
        "D2": a.D2,
        "D3": a.D3,
        "evidence": a.evidence.strip(),
        "note": a.note.strip(),
    }
    try:
        saved, prior_count = review_log.append_review(
            a.review_log,
            rec,
            reject_duplicate=(not has_allow),
            return_prior_count=True,
            overwrite_reason=reason if has_allow else None,
        )
    except review_log.DuplicateReviewError as e:
        print("提交被拒绝（重复提交）：" + str(e))
        return 2
    except review_log.OverwriteReasonError as e:
        print("提交被拒绝（覆写原因无效）：" + str(e))
        return 3
    except review_log.ReviewLogError as e:
        print("提交失败：" + str(e))
        return 1

    if a.as_json:
        out_obj = {
            "ok": True,
            "review_id": saved["review_id"],
            "pack_id": saved["pack_id"],
            "case_id": saved["case_id"],
            "overwritten": prior_count > 0,
            "prior_count": prior_count,
        }
        if saved.get("supersedes_review_id"):
            out_obj["supersedes_review_id"] = saved["supersedes_review_id"]
        print(json.dumps(out_obj, ensure_ascii=False, separators=(",", ":")))
        return 0

    if prior_count > 0:
        print(
            f"更正评分提交成功（已追加审计记录，替代此前 {prior_count} 条旧记录；"
            f"更正原因：{saved.get('overwrite_reason', '')}；汇总时实时取最新一条生效）。"
        )
    else:
        print("评分提交成功。")
    print(f"review_id={saved['review_id']}  pack_id={saved['pack_id']}  case_id={saved['case_id']}")
    print("本次提交没有读取或显示其他评委的评分。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
