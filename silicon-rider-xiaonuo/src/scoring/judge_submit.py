# -*- coding: utf-8 -*-
"""评委提交单条评分：默认一案一评防重、只追加到中心评审日志且不显示其他评委分数；
仅人工显式纠错时才可通过 --allow-override --override-reason 追加更正；
支持 --check-missing 无泄密查询指定评委的未交案例清单。
"""
from pathlib import Path
import sys, json, argparse

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import review_log

ap = argparse.ArgumentParser()
ap.add_argument("--pack-dir", required=True, help="评委拿到的 leaderboard/blind/<pack_id>/ 目录")
ap.add_argument("--judge-id", required=True, help="评委唯一 ID")
ap.add_argument("--check-missing", action="store_true",
                help="只读检查该评委在当前盲评包下已提交与缺失的 case 编号（绝不输出任何分数或其他评委信息）")
ap.add_argument("--case-id", default=None)
ap.add_argument("--judge-model", default=None, help="评委模型/姓名，例如 gpt-5、human-A")
ap.add_argument("--D1", type=float, default=None)
ap.add_argument("--D2", type=float, default=None)
ap.add_argument("--D3", type=float, default=None)
ap.add_argument("--evidence", default=None, help="至少引用 2 条事实卡证据，例如 [E01] [F02]")
ap.add_argument("--note", default="", help="最强反证/备注")
ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG))
ap.add_argument("--allow-override", action="store_true",
                help="仅人工纠错/更正时使用：允许同一评委追加更正记录覆盖旧分（须同时填写 --override-reason）")
ap.add_argument("--override-reason", default="",
                help="配合 --allow-override 必填：说明本次更正旧评分的具体原因（写入审计日志）")
a = ap.parse_args()

pack_dir = Path(a.pack_dir).resolve()
manifest_path = pack_dir / "pack.json"
if not manifest_path.exists():
    manifest_path = pack_dir / "verdict.draft.json"   # 兼容旧盲评包
if not manifest_path.exists():
    print(f"找不到盲评包清单：{pack_dir / 'pack.json'}")
    sys.exit(1)
try:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
except Exception as e:
    print(f"盲评包清单读取失败：{e}")
    sys.exit(1)

pack_id = manifest.get("pack_id")
case_ids = [c.get("case_id") for c in (manifest.get("cases") or []) if c.get("case_id")]
if not pack_id or not case_ids:
    print(f"盲评包清单缺少有效的 pack_id 或 cases：{manifest_path}")
    sys.exit(1)

if a.check_missing:
    try:
        status = review_log.missing_cases_for_judge(
            a.review_log, pack_id, case_ids, a.judge_id, judge_model=a.judge_model
        )
    except review_log.ReviewLogError as e:
        print("查询失败：" + str(e))
        sys.exit(1)
    print(json.dumps(status, ensure_ascii=False))
    sys.exit(0)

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
    sys.exit(1)

if a.case_id not in case_ids:
    print(f"pack_id 或 case_id 无效：pack={pack_id} case={a.case_id}")
    print("可用 case：" + ", ".join(case_ids))
    sys.exit(1)
if not a.evidence.strip():
    print("--evidence 不能为空；请至少引用 2 条事实卡证据。")
    sys.exit(1)

rec = {
    "schema_version": review_log.SCHEMA_VERSION,
    "judge_id": a.judge_id.strip(),
    "judge_model": a.judge_model.strip(),
    "pack_id": pack_id,
    "case_id": a.case_id,
    "D1": a.D1, "D2": a.D2, "D3": a.D3,
    "evidence": a.evidence.strip(),
    "note": a.note.strip(),
}
try:
    saved, prior_count = review_log.append_review(
        a.review_log,
        rec,
        reject_duplicate=(not a.allow_override),
        return_prior_count=True,
        override_reason=a.override_reason,
    )
except review_log.DuplicateReviewError as e:
    print("提交被拒绝（重复提交）：" + str(e))
    sys.exit(2)
except review_log.ReviewLogError as e:
    print("提交失败：" + str(e))
    sys.exit(1)

if prior_count > 0:
    print(
        f"更正评分提交成功（已追加审计记录，替代此前 {prior_count} 条旧记录；"
        f"更正原因：{saved.get('override_reason', '')}；汇总时实时取最新一条生效）。"
    )
else:
    print("评分提交成功。")
print(f"review_id={saved['review_id']}  pack_id={saved['pack_id']}  case_id={saved['case_id']}")
print("本次提交没有读取或显示其他评委的评分。")
