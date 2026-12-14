#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""角色隔离、代码冻结、双区匿名包脱敏与独立客观缓存审计工具（tools/isolation_audit.py）。

核查六项核心纪律：
1. 仓库核心评分与浏览器剧本哈希是否与开局 protocol.json 记录的 env_commit 一致；
2. 选手打包冻结 t1 后的沙盒源码哈希是否与 code_sha256 一致（防打完卡后补改代码），且未打包前无预生成 评分.json；
3. 临时草稿目录 draft/ 是否已按规定清空；
4. 匿名盲评包【盲评可读区】是否彻底脱敏（零模型真名泄露、零客观分数泄露、无违禁文件、含完整 12 张连环画）；
5. 新版 xiaonuo-pack-v2 匿名包的【sealed/ 封存区】结构、manifest.json、token_usage.json、deliverables/ 完整性、
   session/session_meta.json 与封存区模型名脱敏是否达标（同时向后兼容不带 sealed/ 的老 v1 盲评包）；
6. 独立客观分缓存 leaderboard/objective-cache/ 是否严格不含 D 层字段且防篡改摘要与当前 env_commit 一致。
"""
from __future__ import annotations

from pathlib import Path
import argparse
import hashlib
import json
import re
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "src" / "scoring"))

import objective_cache  # noqa: E402
from start_run import (  # noqa: E402
    compute_env_commit,
    compute_workspace_sha256,
    verify_file_matches_mock_backend,
)

FORBIDDEN_BLIND_FILES = {
    "评分.json",
    "result.json",
    "protocol.json",
    "wave_trace.jsonl",
    "audit_report.md",
    "token_usage.json",
}
FORBIDDEN_SEALED_FILES = {"评分.json", "result.json", "wave_trace.jsonl", "audit_report.md"}
TEXT_SUFFIXES = {".md", ".json", ".jsonl", ".html", ".htm", ".css", ".js", ".mjs", ".svg", ".txt", ".xml", ".log"}


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _check_tokens_in_file(
    file_path: Path,
    rel_label: str,
    secret_tokens: set[str],
    issues: list[str],
    *,
    zone_label: str,
) -> None:
    try:
        content = file_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return
    for tok in secret_tokens:
        if re.search(re.escape(tok), content, flags=re.IGNORECASE):
            issues.append(f"{zone_label} {rel_label} 泄露模型或运行身份标识: {tok!r}")


def _audit_sealed_zone(
    pdir: Path,
    pid: str,
    pack_case_ids: list[str],
    secret_tokens: set[str],
    issues: list[str],
) -> None:
    readme_p = pdir / "README.md"
    if not readme_p.is_file() or "sealed/" not in readme_p.read_text(encoding="utf-8", errors="ignore"):
        issues.append(f"v2 匿名包 {pid}/README.md 未醒目声明严禁读取 sealed/ 封存区")

    sealed_dir = pdir / "sealed"
    if not sealed_dir.is_dir():
        issues.append(f"v2 匿名包 {pid} 缺少 sealed/ 封存区目录")
        return

    warn_txt = sealed_dir / "DO_NOT_READ_DURING_BLIND_REVIEW.txt"
    if not warn_txt.is_file() or warn_txt.stat().st_size == 0:
        issues.append(f"v2 匿名包 {pid}/sealed 缺少隔离警告文件 DO_NOT_READ_DURING_BLIND_REVIEW.txt")

    # 封存区严禁混入客观评分结果文件
    for f in sealed_dir.rglob("*"):
        if f.is_file() and f.name in FORBIDDEN_SEALED_FILES:
            issues.append(f"v2 匿名包 {pid}/sealed 混入不应存在的评分产物: {f.relative_to(pdir)}")

    manifest_p = sealed_dir / "manifest.json"
    if not manifest_p.is_file():
        issues.append(f"v2 匿名包 {pid}/sealed 缺少 manifest.json")
        return

    _check_tokens_in_file(manifest_p, f"{pid}/sealed/manifest.json", secret_tokens, issues, zone_label="封存区")
    try:
        manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    except Exception as e:
        issues.append(f"v2 匿名包 {pid}/sealed/manifest.json JSON 解析失败: {e}")
        return

    if int(manifest.get("schema_version") or 0) != 2 or manifest.get("format_version") != "xiaonuo-pack-v2":
        issues.append(f"v2 匿名包 {pid}/sealed/manifest.json 版本字段不符合 xiaonuo-pack-v2 规范")
    if manifest.get("pack_id") != pid:
        issues.append(f"v2 匿名包 {pid}/sealed/manifest.json 的 pack_id ({manifest.get('pack_id')}) 与目录名不一致")
    if manifest.get("blind_judge_forbidden") is not True:
        issues.append(f"v2 匿名包 {pid}/sealed/manifest.json 缺少 blind_judge_forbidden=true 隔离声明")

    manifest_cases = manifest.get("cases")
    if not isinstance(manifest_cases, list) or not manifest_cases:
        issues.append(f"v2 匿名包 {pid}/sealed/manifest.json 缺少有效 cases 列表")
        return

    by_cid = {str(c.get("case_id") or ""): c for c in manifest_cases if isinstance(c, dict)}
    for cid in pack_case_ids:
        if cid not in by_cid:
            issues.append(f"v2 匿名包 {pid}/sealed/manifest.json 缺失案例 {cid} 的封存条目")

    for cid, cmeta in by_cid.items():
        if not cid:
            issues.append(f"v2 匿名包 {pid}/sealed/manifest.json 存在空 case_id 条目")
            continue

        # 1) 校验脱敏 protocol.json
        proto_rel = cmeta.get("protocol_file") or f"cases/{cid}/protocol.json"
        proto_p = (sealed_dir / proto_rel).resolve()
        sealed_proto = None
        if not proto_p.is_file():
            issues.append(f"v2 匿名包 {pid}/sealed 缺少 {proto_rel}")
        else:
            _check_tokens_in_file(proto_p, f"{pid}/sealed/{proto_rel}", secret_tokens, issues, zone_label="封存区")
            try:
                sealed_proto = json.loads(proto_p.read_text(encoding="utf-8"))
                if not isinstance(sealed_proto, dict):
                    issues.append(f"v2 匿名包 {pid}/sealed/{proto_rel} 不是合法 JSON 对象")
                    sealed_proto = None
            except Exception as e:
                issues.append(f"v2 匿名包 {pid}/sealed/{proto_rel} 解析失败: {e}")

        # 2) 校验 token_usage.json
        tok_rel = cmeta.get("token_usage_file") or f"cases/{cid}/token_usage.json"
        tok_p = (sealed_dir / tok_rel).resolve()
        if not tok_p.is_file():
            issues.append(f"v2 匿名包 {pid}/sealed 缺少 {tok_rel}")
        else:
            try:
                tok_obj = json.loads(tok_p.read_text(encoding="utf-8"))
                if not isinstance(tok_obj, dict):
                    issues.append(f"v2 匿名包 {pid}/sealed/{tok_rel} 顶层必须是 JSON 对象")
            except Exception as e:
                issues.append(f"v2 匿名包 {pid}/sealed/{tok_rel} 不是合法 JSON: {e}")

        # 3) 校验 deliverables/workspace/ 完整性与官方 mock_backend.js
        deliv_rel = cmeta.get("deliverables_dir") or f"cases/{cid}/deliverables"
        deliv_dir = (sealed_dir / deliv_rel).resolve()
        deliv_ws = deliv_dir / "workspace"
        if not deliv_ws.is_dir() or not (deliv_ws / "index.html").is_file():
            issues.append(f"v2 匿名包 {pid}/sealed/{deliv_rel} 缺少完整冻结交付物 workspace/index.html")
        else:
            if not verify_file_matches_mock_backend(deliv_ws / "mock_backend.js", ROOT):
                issues.append(f"v2 匿名包 {pid}/sealed/{deliv_rel}/workspace/mock_backend.js 缺失或与官方只读原件不一致")
            rec_deliv_sha = cmeta.get("deliverables_sha256")
            if rec_deliv_sha:
                actual_deliv_sha = compute_workspace_sha256(deliv_dir)
                if actual_deliv_sha != rec_deliv_sha:
                    issues.append(f"v2 匿名包 {pid}/sealed/{deliv_rel} 的 deliverables_sha256 校验不匹配")
            if isinstance(sealed_proto, dict) and sealed_proto.get("code_sha256"):
                actual_ws_sha = compute_workspace_sha256(deliv_ws)
                if actual_ws_sha != sealed_proto["code_sha256"]:
                    issues.append(f"v2 匿名包 {pid}/sealed/{deliv_rel}/workspace 与封存 protocol.json 的 code_sha256 不一致")

        # 4) 校验 session/session_meta.json 与脱敏会话日志
        sess_meta_rel = cmeta.get("session_meta_file") or f"cases/{cid}/session/session_meta.json"
        sess_meta_p = (sealed_dir / sess_meta_rel).resolve()
        if not sess_meta_p.is_file():
            issues.append(f"v2 匿名包 {pid}/sealed 缺少 {sess_meta_rel}")
        else:
            sess_dir = sess_meta_p.parent
            try:
                smeta = json.loads(sess_meta_p.read_text(encoding="utf-8"))
            except Exception as e:
                issues.append(f"v2 匿名包 {pid}/sealed/{sess_meta_rel} 解析失败: {e}")
                smeta = None
            if isinstance(smeta, dict):
                status = smeta.get("status")
                if status not in {"captured", "missing"}:
                    issues.append(f"v2 匿名包 {pid}/sealed/{sess_meta_rel} 的 status 非法: {status!r}")
                elif status == "captured":
                    tf_name = smeta.get("transcript_file")
                    if not tf_name or not (sess_dir / tf_name).is_file():
                        issues.append(f"v2 匿名包 {pid}/sealed/{cid}/session 标明 captured 但缺少脱敏会话文件 {tf_name!r}")
                    else:
                        tf_path = sess_dir / tf_name
                        rec_sha = smeta.get("redacted_sha256")
                        if rec_sha and _sha256_file(tf_path) != rec_sha:
                            issues.append(f"v2 匿名包 {pid}/sealed/{cid}/session/{tf_name} 的 redacted_sha256 校验失败")
            for sf in sess_dir.rglob("*"):
                if sf.is_file() and sf.suffix.lower() in TEXT_SUFFIXES:
                    _check_tokens_in_file(
                        sf,
                        f"{pid}/{sf.relative_to(pdir).as_posix()}",
                        secret_tokens,
                        issues,
                        zone_label="封存区会话",
                    )


def audit_isolation(
    runs_dir: Path | None = None,
    blind_dir: Path | None = None,
    blind_maps_dir: Path | None = None,
    draft_dir: Path | None = None,
    objective_cache_dir: Path | None = None,
) -> dict:
    runs_dir = (runs_dir or (ROOT / "runs")).resolve()
    blind_dir = (blind_dir or (ROOT / "leaderboard" / "blind")).resolve()
    blind_maps_dir = (blind_maps_dir or (ROOT / "leaderboard" / "blind-maps")).resolve()
    draft_dir = (draft_dir or (ROOT / "draft")).resolve()
    objective_cache_dir = (
        objective_cache_dir.resolve()
        if objective_cache_dir is not None
        else objective_cache.DEFAULT_CACHE_DIR.resolve()
    )

    issues: list[str] = []
    current_env = compute_env_commit(ROOT)

    # 1. 检查 draft/ 是否清空
    if draft_dir.exists():
        leftovers = [str(p.relative_to(draft_dir)) for p in draft_dir.rglob("*") if p.is_file()]
        if leftovers:
            issues.append(f"draft/ 目录未清空，残留文件: {leftovers[:5]}")

    # 2. 检查每个 run 的环境承诺、未打包前零预评分纪律与 t1 代码冻结承诺
    checked_runs = 0
    if runs_dir.exists():
        for rdir in sorted(runs_dir.iterdir()):
            proto_path = rdir / "protocol.json"
            if not rdir.is_dir() or not proto_path.exists():
                continue
            checked_runs += 1
            proto = json.loads(proto_path.read_text(encoding="utf-8"))
            recorded_env = proto.get("env_commit")
            if recorded_env and recorded_env != current_env:
                issues.append(f"运行 {rdir.name} 的 env_commit 与当前仓库评测脚本哈希不一致（疑似中途修改评测脚本）")
            timing = proto.get("timing") or {}
            if not timing.get("end_iso") and (rdir / "评分.json").exists():
                issues.append(f"运行 {rdir.name} 尚未冻结打包却已存在 评分.json（疑似选手阶段提前跑分）")
            frozen_sha = proto.get("code_sha256")
            ws = rdir / "workspace"
            if ws.exists():
                if not verify_file_matches_mock_backend(ws / "mock_backend.js", ROOT):
                    issues.append(f"运行 {rdir.name} 的 workspace/mock_backend.js 缺失或遭到篡改（违反只读模拟后端契约）")
            if frozen_sha and ws.exists():
                actual_sha = compute_workspace_sha256(ws)
                if actual_sha != frozen_sha:
                    issues.append(f"运行 {rdir.name} 在打包冻结 t1 后沙盒代码发生变动（code_sha256 不匹配）")

    # 3. 检查匿名盲评包（区分盲评可读区与 sealed/ 封存区，并向后兼容老 v1 包）
    checked_packs = 0
    v2_packs = 0
    legacy_v1_packs = 0
    map_by_pack: dict[str, dict] = {}
    if blind_maps_dir.exists():
        for mf in blind_maps_dir.glob("*.blind-map.json"):
            try:
                bm = json.loads(mf.read_text(encoding="utf-8"))
                if bm.get("pack_id"):
                    map_by_pack[bm["pack_id"]] = bm
            except Exception:
                continue

    cfg_p = ROOT / "configs" / "benchmark.json"
    min_panels = 12
    if cfg_p.exists():
        try:
            min_panels = max(
                10,
                int(json.loads(cfg_p.read_text(encoding="utf-8")).get("storyboard", {}).get("expected_panel_count", 12)),
            )
        except Exception:
            min_panels = 12

    if blind_dir.exists():
        for pdir in sorted(blind_dir.iterdir()):
            if not pdir.is_dir():
                continue
            checked_packs += 1
            pid = pdir.name
            bm = map_by_pack.get(pid) or {}
            secret_tokens: set[str] = set()
            for tok in (bm.get("model"), bm.get("model_id")):
                if tok and len(str(tok).strip()) >= 3:
                    secret_tokens.add(str(tok).strip())
            for cmeta in (bm.get("cases") or {}).values():
                rname = (cmeta or {}).get("run")
                if rname and len(str(rname).strip()) >= 3:
                    secret_tokens.add(str(rname).strip())

            pack_meta: dict = {}
            pack_json_p = pdir / "pack.json"
            if pack_json_p.is_file():
                try:
                    pack_meta = json.loads(pack_json_p.read_text(encoding="utf-8"))
                except Exception as e:
                    issues.append(f"盲评包 {pid}/pack.json 解析失败: {e}")

            case_dirs = sorted(c for c in pdir.glob("case-*") if c.is_dir())
            pack_case_ids = [c.name for c in case_dirs]
            for cdir in case_dirs:
                sb_md = cdir / "STORYBOARD.md"
                sb_dir = cdir / "storyboard"
                pngs = list(sb_dir.glob("*.png")) if sb_dir.is_dir() else []
                if not sb_md.exists() or len(pngs) < min_panels:
                    issues.append(
                        f"盲评包 {pid}/{cdir.name} 缺少完整《交互状态连环画》（STORYBOARD.md 存在={sb_md.exists()}，PNG 数={len(pngs)}/{min_panels}）"
                    )
                if not verify_file_matches_mock_backend(cdir / "code" / "mock_backend.js", ROOT):
                    issues.append(f"盲评包 {pid}/{cdir.name}/code/mock_backend.js 缺失或与官方只读原件不一致")

            # 3a. 审计【盲评可读区】（排除 sealed/ 目录）
            for f in pdir.rglob("*"):
                if not f.is_file():
                    continue
                rel = f.relative_to(pdir)
                if rel.parts and rel.parts[0] == "sealed":
                    continue
                if f.name in FORBIDDEN_BLIND_FILES:
                    issues.append(f"盲评包可读区 {pid} 混入违禁成绩/协议文件: {rel}")
                    continue
                if f.suffix.lower() in TEXT_SUFFIXES:
                    try:
                        content = f.read_text(encoding="utf-8", errors="ignore")
                    except Exception:
                        continue
                    for tok in secret_tokens:
                        if re.search(re.escape(tok), content, flags=re.IGNORECASE):
                            issues.append(f"盲评包 {pid}/{rel} 泄露模型或运行身份标识: {tok!r}")
                    for score_kw in ("A_outcome", "B_efficiency", "C_quality", "total_objective_70", "endToEndSeconds"):
                        if score_kw in content:
                            issues.append(f"盲评包 {pid}/{rel} 疑似混入客观分或计时字段: {score_kw}")

            # 3b. 区分 v2 双区包与历史 v1 包
            is_v2 = (pack_meta.get("format_version") == "xiaonuo-pack-v2") or (pdir / "sealed").exists()
            if is_v2:
                v2_packs += 1
                _audit_sealed_zone(pdir, pid, pack_case_ids, secret_tokens, issues)
            else:
                legacy_v1_packs += 1

    # 4. 检查独立客观分缓存 leaderboard/objective-cache/ 无 D 层字段且防篡改合法
    cache_rep = objective_cache.audit_cache_dir(objective_cache_dir, expected_env_commit=current_env)
    issues.extend(cache_rep["issues"])

    return {
        "ok": len(issues) == 0,
        "checked_runs": checked_runs,
        "checked_packs": checked_packs,
        "v2_packs": v2_packs,
        "legacy_v1_packs": legacy_v1_packs,
        "checked_cache_files": cache_rep["checked_files"],
        "issues": issues,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="执行基准隔离、代码冻结、双区匿名包脱敏与客观缓存审计")
    ap.add_argument("--runs-dir", default=None)
    ap.add_argument("--blind-dir", default=None)
    ap.add_argument("--blind-maps-dir", default=None)
    ap.add_argument("--draft-dir", default=None)
    ap.add_argument("--objective-cache-dir", default=None)
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    rep = audit_isolation(
        runs_dir=Path(args.runs_dir) if args.runs_dir else None,
        blind_dir=Path(args.blind_dir) if args.blind_dir else None,
        blind_maps_dir=Path(args.blind_maps_dir) if args.blind_maps_dir else None,
        draft_dir=Path(args.draft_dir) if args.draft_dir else None,
        objective_cache_dir=Path(args.objective_cache_dir) if args.objective_cache_dir else None,
    )
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["ok"] or not args.strict else 1

    print(
        f"隔离与脱敏审计：检查运行目录 {rep['checked_runs']} 个，"
        f"盲评包 {rep['checked_packs']} 个（v2 双区包 {rep['v2_packs']} 个，历史 v1 兼容包 {rep['legacy_v1_packs']} 个），"
        f"独立客观缓存 {rep['checked_cache_files']} 份"
    )
    if rep["ok"]:
        print("OK：未发现脚本篡改、代码冻结点后改动、草稿残留、连环画缺失、盲评/封存区泄密或客观缓存篡改。")
        return 0
    for iss in rep["issues"]:
        print("  !! " + iss)
    return 1 if args.strict else 0


if __name__ == "__main__":
    raise SystemExit(main())
