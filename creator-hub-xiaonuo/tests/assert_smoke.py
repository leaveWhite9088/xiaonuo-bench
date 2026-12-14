#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双基线（加空壳基线）端到端全链路产物、双区匿名包、会话脱敏、独立缓存与离线凭包统分严格断言（tests/assert_smoke.py）。"""
from __future__ import annotations

from pathlib import Path
import json
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "scoring"))
import objective_cache  # noqa: E402


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python tests/assert_smoke.py <tmp_dir>")
        return 1

    tmp = Path(sys.argv[1]).resolve()
    runs_dir = tmp / "runs"
    blind_dir = tmp / "blind"
    blind_maps_dir = tmp / "blind-maps"
    verdicts_dir = tmp / "verdicts"
    cache_dir = tmp / "objective-cache"
    standalone_cache_dir = tmp / "standalone-cache"
    standalone_verdicts_dir = tmp / "standalone-verdicts"
    scores_md = tmp / "scores.md"
    runs_log = tmp / "runs_log.jsonl"
    review_log_p = tmp / "reviews.jsonl"

    errors: list[str] = []

    def check(cond: bool, msg: str):
        if not cond:
            errors.append(msg)

    # 1. 核查生命周期台账 runs_log.jsonl 留档齐全
    check(runs_log.exists(), "缺少运行生命周期台账 runs_log.jsonl")
    if runs_log.exists():
        events = [json.loads(line)["event_type"] for line in runs_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        check(events.count("start") == 3, f"runs_log.jsonl start 事件数应为 3，实测 {events.count('start')}")
        check(events.count("pack") >= 3, f"runs_log.jsonl pack 事件数应 >= 3，实测 {events.count('pack')}")
        check(events.count("finalize") >= 3, f"runs_log.jsonl finalize 事件数应 >= 3，实测 {events.count('finalize')}")

    # 2. 核查每个双区匿名包均符合 xiaonuo-pack-v2（12 张连环画 + sealed/ 封存区 + 会话脱敏/缺失告警）
    packs = [p for p in blind_dir.iterdir() if p.is_dir()] if blind_dir.exists() else []
    check(len(packs) == 3, f"blind/ 下应有 3 个盲评包，实测 {len(packs)}")

    map_by_pack: dict[str, dict] = {}
    if blind_maps_dir.exists():
        for mf in blind_maps_dir.glob("*.blind-map.json"):
            bm = json.loads(mf.read_text(encoding="utf-8"))
            map_by_pack[bm["pack_id"]] = bm

    for p in packs:
        pj = json.loads((p / "pack.json").read_text(encoding="utf-8"))
        check(pj.get("format_version") == "xiaonuo-pack-v2", f"盲评包 {p.name} format_version 不是 xiaonuo-pack-v2")
        check(pj.get("sealed_dir") == "sealed", f"盲评包 {p.name} pack.json 缺少 sealed_dir")
        check(pj.get("sealed_manifest") == "sealed/manifest.json", f"盲评包 {p.name} pack.json 缺少 sealed_manifest")
        readme_txt = (p / "README.md").read_text(encoding="utf-8")
        check("sealed/" in readme_txt, f"盲评包 {p.name}/README.md 未声明严禁读取 sealed/")

        sb_dir = p / "case-01" / "storyboard"
        pngs = sorted(sb_dir.glob("*.png")) if sb_dir.exists() else []
        check(len(pngs) == 12, f"盲评包 {p.name} 应含 12 张连环画截图（S01..S12），实测 {len(pngs)}")
        for img in pngs:
            check(img.stat().st_size > 1000, f"截图文件异常过小: {img}")

        # 校验 sealed/ 封存区完整性
        sealed_dir = p / "sealed"
        check((sealed_dir / "DO_NOT_READ_DURING_BLIND_REVIEW.txt").is_file(), f"缺少 {p.name}/sealed/DO_NOT_READ_DURING_BLIND_REVIEW.txt")
        check((sealed_dir / "manifest.json").is_file(), f"缺少 {p.name}/sealed/manifest.json")
        sc1 = sealed_dir / "cases" / "case-01"
        check((sc1 / "protocol.json").is_file(), f"缺少 {p.name}/sealed/cases/case-01/protocol.json")
        check((sc1 / "token_usage.json").is_file(), f"缺少 {p.name}/sealed/cases/case-01/token_usage.json")
        check((sc1 / "deliverables" / "workspace" / "mock_backend.js").is_file(), f"缺少 {p.name}/sealed/cases/case-01/deliverables/workspace/mock_backend.js")
        smeta_p = sc1 / "session" / "session_meta.json"
        check(smeta_p.is_file(), f"缺少 {p.name}/sealed/cases/case-01/session/session_meta.json")

        bm = map_by_pack.get(p.name) or {}
        mid = bm.get("model_id", "")
        if smeta_p.is_file():
            smeta = json.loads(smeta_p.read_text(encoding="utf-8"))
            if mid == "goldenmodel":
                check(smeta.get("status") == "captured", f"GoldenModel 会话采集状态应为 captured，实测 {smeta.get('status')}")
                tf = sc1 / "session" / str(smeta.get("transcript_file") or "")
                check(tf.is_file(), "GoldenModel 缺少脱敏会话文件 transcript_redacted.*")
                if tf.is_file():
                    redacted_txt = tf.read_text(encoding="utf-8")
                    check("GoldenModel-s1" not in redacted_txt, "脱敏会话仍残留运行名 GoldenModel-s1")
                    check("sk-smokeSecretKey1234567890abcd" not in redacted_txt, "脱敏会话仍残留模拟 API 密钥")
                    check("<MODEL_REDACTED>" in redacted_txt, "脱敏会话缺少 <MODEL_REDACTED> 替换标记")
                    check("<SECRET_REDACTED>" in redacted_txt, "脱敏会话缺少 <SECRET_REDACTED> 替换标记")
            else:
                check(smeta.get("status") == "missing", f"{mid} 禁用自动采集时状态应为 missing，实测 {smeta.get('status')}")
                check(bool(smeta.get("warning")), f"{mid} 会话缺失时应保留明确 warning 说明")

    # 3. 核查评审日志中保留了显式纠错审计链（supersedes_review_id + overwrite_reason）
    if review_log_p.is_file():
        r_rows = [json.loads(line) for line in review_log_p.read_text(encoding="utf-8").splitlines() if line.strip()]
        overwrite_rows = [r for r in r_rows if r.get("supersedes_review_id") and r.get("overwrite_reason")]
        check(len(overwrite_rows) >= 1, "评审日志中未发现显式纠错审计链记录（supersedes_review_id + overwrite_reason）")

    # 4. 核查三档基线的客观分与总分梯度（EmptyStub < NaiveModel < GoldenModel）
    v_stub_p = verdicts_dir / "emptystub.json"
    v_naive_p = verdicts_dir / "naivemodel.json"
    v_gold_p = verdicts_dir / "goldenmodel.json"
    for vp in (v_stub_p, v_naive_p, v_gold_p):
        check(vp.exists(), f"缺少裁决留档文件: {vp}")

    if not errors:
        v_stub = json.loads(v_stub_p.read_text(encoding="utf-8"))["mean"]
        v_naive = json.loads(v_naive_p.read_text(encoding="utf-8"))["mean"]
        v_gold = json.loads(v_gold_p.read_text(encoding="utf-8"))["mean"]

        obj_stub = round(v_stub["A"] + v_stub["B"] + v_stub["C"], 2)
        obj_naive = round(v_naive["A"] + v_naive["B"] + v_naive["C"], 2)
        obj_gold = round(v_gold["A"] + v_gold["B"] + v_gold["C"], 2)

        print(
            f"[梯度摘要 · xiaonuo-v4.0]\n"
            f"  EmptyStub  : A={v_stub['A']:.2f} B={v_stub['B']:.2f} C={v_stub['C']:.2f} (客观={obj_stub:.2f}/70) | D={v_stub['D']:.2f} => 总分={v_stub['total']:.2f}\n"
            f"  NaiveModel : A={v_naive['A']:.2f} B={v_naive['B']:.2f} C={v_naive['C']:.2f} (客观={obj_naive:.2f}/70) | D={v_naive['D']:.2f} => 总分={v_naive['total']:.2f}\n"
            f"  GoldenModel: A={v_gold['A']:.2f} B={v_gold['B']:.2f} C={v_gold['C']:.2f} (客观={obj_gold:.2f}/70) | D={v_gold['D']:.2f} => 总分={v_gold['total']:.2f}"
        )

        # 空壳基线：客观分必须严格为 0
        check(obj_stub == 0.0, f"EmptyStub 客观分应为 0.0，实测 {obj_stub}")

        # 简陋基线
        check(2.0 <= v_naive["A"] <= 14.5, f"NaiveModel A 分超出预期低位区间 [2.0, 14.5]: {v_naive['A']}")
        check(1.5 <= v_naive["C"] <= 13.0, f"NaiveModel C 分超出预期低位区间 [1.5, 13.0]: {v_naive['C']}")
        check(5.0 <= obj_naive <= 30.0, f"NaiveModel 客观总分超出预期区间 [5.0, 30.0]: {obj_naive}")

        # 黄金参考基线
        check(v_gold["A"] >= 28.5, f"GoldenModel A 分应 >= 28.5/30，实测 {v_gold['A']}")
        check(v_gold["C"] >= 23.0, f"GoldenModel C 分应 >= 23.0/25，实测 {v_gold['C']}")
        check(v_gold["B"] >= 13.8, f"GoldenModel B 分应 >= 13.8/15，实测 {v_gold['B']}")
        check(obj_gold >= 66.0, f"GoldenModel 客观总分应 >= 66.0/70，实测 {obj_gold}")
        check(obj_gold - obj_naive >= 40.0, f"黄金基线与简陋基线客观分差距应 >= 40 分，实测 {obj_gold - obj_naive:.2f}")
        check(v_gold["total"] > v_naive["total"] > v_stub["total"], "总分排序未满足 GoldenModel > NaiveModel > EmptyStub")

        # 5. 核查脱离 runs/ 直接凭双区匿名包封存区离线统分的结果一致且已写入独立缓存
        sv_gold_p = standalone_verdicts_dir / "goldenmodel.json"
        check(sv_gold_p.is_file(), f"缺少脱离 runs/ 离线凭包统分的裁决文件: {sv_gold_p}")
        if sv_gold_p.is_file():
            sv_obj = json.loads(sv_gold_p.read_text(encoding="utf-8"))
            sv_mean = sv_obj["mean"]
            sv_obj_70 = round(sv_mean["A"] + sv_mean["B"] + sv_mean["C"], 2)
            check(sv_obj_70 >= 66.0, f"离线凭包统分 GoldenModel 客观分应 >= 66.0/70，实测 {sv_obj_70}")
            check(abs(sv_mean["A"] - v_gold["A"]) <= 0.5, f"离线凭包统分 A 分与本地统分偏差过大: {sv_mean['A']} vs {v_gold['A']}")
            check(sv_obj["runs"][0]["objective_source"] == "cached", f"二次凭包统分应命中独立缓存 cached，实测 {sv_obj['runs'][0]['objective_source']}")
        sc_rep = objective_cache.audit_cache_dir(standalone_cache_dir)
        check(sc_rep["ok"] and sc_rep["checked_files"] == 1, f"离线凭包独立缓存校验异常: {sc_rep}")

    # 6. 核查独立客观缓存目录 objective-cache/ 落盘完整且无 D 层字段、防篡改合法
    cache_rep = objective_cache.audit_cache_dir(cache_dir)
    check(cache_rep["ok"], f"独立客观缓存目录校验失败: {cache_rep['issues']}")
    check(cache_rep["checked_files"] == 3, f"objective-cache/ 应含 3 份缓存，实测 {cache_rep['checked_files']}")
    for rname in ("EmptyStub", "NaiveModel", "GoldenModel-s1"):
        check((cache_dir / f"{rname}.json").is_file(), f"独立客观缓存缺失: {rname}.json")
        for fn in ("protocol.json", "token_usage.json", "result.json", "评分.json", "audit_report.md", "wave_trace.jsonl"):
            fp = runs_dir / rname / fn
            check(fp.exists(), f"运行留档缺失: {rname}/{fn}")

    # 7. 核查排行榜 scores.md 已按名次正确生成
    check(scores_md.exists(), "缺少排行榜文件 scores.md")
    if scores_md.exists():
        md_txt = scores_md.read_text(encoding="utf-8")
        check("| 1 | goldenmodel |" in md_txt, "scores.md 第一名不是 goldenmodel")
        check("| 2 | naivemodel |" in md_txt, "scores.md 第二名不是 naivemodel")
        check("| 3 | emptystub |" in md_txt, "scores.md 第三名不是 emptystub")

    if errors:
        print("双基线与全链路断言失败：")
        for e in errors:
            print("  !! " + e)
        return 1

    print("[ASSERT PASSED] 空壳/简陋/黄金三基线 + 双区匿名包 + 会话脱敏/缺失告警 + 独立缓存 + 离线凭包统分验证全部通过！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
