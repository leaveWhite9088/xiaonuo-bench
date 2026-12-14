#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""两角色信任域隔离、官方组件完整性、双快照防篡改与盲评包脱敏审计工具（tools/isolation_audit.py · xiaonuo-v5.0）。"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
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
from start_run import compute_env_commit  # noqa: E402

FORBIDDEN_BLIND_FILES = {"评分.json", "result.json", "protocol.json", "token_usage.json"}
FORBIDDEN_SEALED_FILES = {"评分.json", "result.json"}
FORBIDDEN_BLIND_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm"}
STAGE2_MARKER_FILES = ("TASK_STAGE2.md", "CONTRACT_STAGE2.md", "smoke_stage2.py")
FORBIDDEN_SCORE_KEYWORDS = (
    "total_objective_80",
    "total_objective_70",
    "core_55_raw",
    "E_efficiency_pace",
    "endToEndSeconds",
    "deliverables_hash",
    "scoring_hash",
    "attestation",
)
SEALED_REQUIRED_DELIVERABLES = (
    "snapshots/stage1/streamforge/parser.py",
    "snapshots/stage1/streamforge/server.py",
    "workspace/streamforge/parser.py",
    "workspace/streamforge/server.py",
    "workspace/cli/sfctl.ts",
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _audit_sealed_zone(
    pdir: Path,
    pid: str,
    pack_meta: dict,
    secrets_set: set[str],
    issues: list[str],
) -> None:
    if pack_meta.get("format_version") != "xiaonuo-pack-v2":
        issues.append(f"双区盲评包 {pid} 的 pack.json 缺少 format_version='xiaonuo-pack-v2'")

    readme_path = pdir / "README.md"
    if not readme_path.is_file():
        issues.append(f"双区盲评包 {pid} 缺失盲评入口 README.md")
    else:
        rtxt = readme_path.read_text(encoding="utf-8", errors="ignore")
        if "sealed" not in rtxt.lower():
            issues.append(f"双区盲评包 {pid}/README.md 未醒目声明严禁读取 sealed/ 目录")

    sealed_dir = pdir / "sealed"
    if not sealed_dir.is_dir():
        issues.append(f"双区盲评包 {pid} 缺失 sealed/ 封存区目录")
        return

    warn_path = sealed_dir / "DO_NOT_READ_DURING_BLIND_REVIEW.txt"
    if not warn_path.is_file() or not warn_path.read_text(encoding="utf-8", errors="ignore").strip():
        issues.append(f"双区盲评包 {pid} 缺失 sealed/DO_NOT_READ_DURING_BLIND_REVIEW.txt")

    for sf in sealed_dir.rglob("*"):
        if sf.is_file() and sf.name in FORBIDDEN_SEALED_FILES:
            issues.append(f"双区盲评包 {pid} 封存区混入违禁评分文件: {sf.relative_to(pdir)}")

    manifest_path = sealed_dir / "manifest.json"
    if not manifest_path.is_file():
        issues.append(f"双区盲评包 {pid} 缺失 sealed/manifest.json")
        return

    try:
        smanifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        issues.append(f"双区盲评包 {pid} 的 sealed/manifest.json 解析失败: {e}")
        return

    if not isinstance(smanifest, dict):
        issues.append(f"双区盲评包 {pid} 的 sealed/manifest.json 必须是 JSON object")
        return
    if smanifest.get("schema_version") != 2 or smanifest.get("format_version") != "xiaonuo-pack-v2":
        issues.append(f"双区盲评包 {pid} 的 sealed/manifest.json 版本字段异常")
    if smanifest.get("pack_id") != pid:
        issues.append(f"双区盲评包 {pid} 的 sealed/manifest.json pack_id 不匹配")
    if smanifest.get("blind_judge_forbidden") is not True:
        issues.append(f"双区盲评包 {pid} 的 sealed/manifest.json 缺少 blind_judge_forbidden=true")

    expected_cases = [c.get("case_id") for c in (pack_meta.get("cases") or []) if isinstance(c, dict) and c.get("case_id")]
    sealed_cases = smanifest.get("cases")
    if not isinstance(sealed_cases, list) or not sealed_cases:
        issues.append(f"双区盲评包 {pid} 的 sealed/manifest.json 缺少 cases 列表")
        return

    by_cid = {c.get("case_id"): c for c in sealed_cases if isinstance(c, dict) and c.get("case_id")}
    for cid in expected_cases:
        if cid not in by_cid:
            issues.append(f"双区盲评包 {pid} 的 sealed/manifest.json 缺少案例 {cid}")
            continue
        centry = by_cid[cid]

        # 1) protocol.json 校验 + 脱敏扫描
        proto_rel = centry.get("protocol_file") or f"cases/{cid}/protocol.json"
        proto_path = sealed_dir / proto_rel
        sealed_proto = None
        if not proto_path.is_file():
            issues.append(f"双区盲评包 {pid} 封存区缺失 {proto_rel}")
        else:
            proto_txt = proto_path.read_text(encoding="utf-8", errors="ignore")
            for tok in secrets_set:
                if re.search(re.escape(tok), proto_txt, flags=re.IGNORECASE):
                    issues.append(f"双区盲评包 {pid}/sealed/{proto_rel} 泄露未脱敏身份标识: {tok!r}")
            try:
                sealed_proto = json.loads(proto_txt)
            except Exception as e:
                issues.append(f"双区盲评包 {pid}/sealed/{proto_rel} JSON 解析失败: {e}")
            else:
                if sealed_proto.get("status") != "packed" or not (sealed_proto.get("timing") or {}).get("end_iso"):
                    issues.append(f"双区盲评包 {pid}/sealed/{proto_rel} 缺少已冻结状态或 end_iso")

        # 2) token_usage.json 校验
        tu_rel = centry.get("token_usage_file") or f"cases/{cid}/token_usage.json"
        tu_path = sealed_dir / tu_rel
        if not tu_path.is_file():
            issues.append(f"双区盲评包 {pid} 封存区缺失 {tu_rel}")
        else:
            try:
                tu_obj = json.loads(tu_path.read_text(encoding="utf-8"))
                if not isinstance(tu_obj, dict):
                    issues.append(f"双区盲评包 {pid}/sealed/{tu_rel} 必须是 JSON object")
            except Exception as e:
                issues.append(f"双区盲评包 {pid}/sealed/{tu_rel} JSON 解析失败: {e}")

        # 3) deliverables/ 完整性与双快照哈希核验
        deliv_rel = centry.get("deliverables_dir") or f"cases/{cid}/deliverables"
        deliv_dir = sealed_dir / deliv_rel
        if not deliv_dir.is_dir():
            issues.append(f"双区盲评包 {pid} 封存区缺失交付物目录 {deliv_rel}")
        else:
            missing_deliv = [rel for rel in SEALED_REQUIRED_DELIVERABLES if not (deliv_dir / rel).is_file()]
            if missing_deliv:
                issues.append(f"双区盲评包 {pid}/sealed/{deliv_rel} 缺失关键交付物: {missing_deliv}")
            else:
                if sealed_proto:
                    s1_expect = (sealed_proto.get("stage1_snapshot") or {}).get("sha256")
                    ws_expect = sealed_proto.get("code_sha256")
                    if s1_expect and objective_cache.compute_workspace_sha256(deliv_dir / "snapshots" / "stage1") != s1_expect:
                        issues.append(f"双区盲评包 {pid}/sealed/{deliv_rel} 的 Stage 1 快照哈希与 protocol.json 不一致")
                    if ws_expect and objective_cache.compute_workspace_sha256(deliv_dir / "workspace") != ws_expect:
                        issues.append(f"双区盲评包 {pid}/sealed/{deliv_rel} 的终局工作区哈希与 protocol.json 不一致")
                if centry.get("deliverables_sha256"):
                    actual_deliv_sha = objective_cache.compute_workspace_sha256(deliv_dir)
                    if actual_deliv_sha != centry["deliverables_sha256"]:
                        issues.append(f"双区盲评包 {pid}/sealed/{deliv_rel} 交付物树哈希被篡改")

        # 4) session/ 元数据、文件一致性与脱敏扫描
        smeta_rel = centry.get("session_meta_file") or f"cases/{cid}/session/session_meta.json"
        smeta_path = sealed_dir / smeta_rel
        if not smeta_path.is_file():
            issues.append(f"双区盲评包 {pid} 封存区缺失 {smeta_rel}")
        else:
            try:
                smeta = json.loads(smeta_path.read_text(encoding="utf-8"))
            except Exception as e:
                issues.append(f"双区盲评包 {pid}/sealed/{smeta_rel} JSON 解析失败: {e}")
            else:
                st = smeta.get("status")
                if st not in ("captured", "missing"):
                    issues.append(f"双区盲评包 {pid}/sealed/{smeta_rel} status 无效: {st!r}")
                if centry.get("session_status") and centry.get("session_status") != st:
                    issues.append(f"双区盲评包 {pid} manifest.json 与 session_meta.json 的 session_status 不一致")
                if smeta.get("redaction_applied") is not True:
                    issues.append(f"双区盲评包 {pid}/sealed/{smeta_rel} 未标记 redaction_applied=true")
                if st == "captured":
                    tname = smeta.get("transcript_file")
                    tpath = (smeta_path.parent / tname) if tname else None
                    if not tpath or not tpath.is_file():
                        issues.append(f"双区盲评包 {pid} 会话状态为 captured 但缺失脱敏转录文件 {tname!r}")
                    elif smeta.get("redacted_sha256") and _sha256_file(tpath) != smeta["redacted_sha256"]:
                        issues.append(f"双区盲评包 {pid} 脱敏会话文件 {tname} 哈希校验失败")

            for sfile in smeta_path.parent.rglob("*"):
                if not sfile.is_file():
                    continue
                stxt = sfile.read_text(encoding="utf-8", errors="ignore")
                for tok in secrets_set:
                    if re.search(re.escape(tok), stxt, flags=re.IGNORECASE):
                        issues.append(f"双区盲评包 {pid}/{sfile.relative_to(pdir)} 会话目录泄露未脱敏身份标识: {tok!r}")


def audit_isolation(
    *,
    runs_dir: Path | None = None,
    blind_dir: Path | None = None,
    blind_maps_dir: Path | None = None,
    cache_dir: Path | None = None,
    draft_dir: Path | None = None,
) -> dict:
    runs_dir = (runs_dir or (ROOT / "runs")).resolve()
    blind_dir = (blind_dir or (ROOT / "leaderboard" / "blind")).resolve()
    blind_maps_dir = (blind_maps_dir or (ROOT / "leaderboard" / "blind-maps")).resolve()
    cache_dir = (cache_dir or (ROOT / "leaderboard" / "objective-cache")).resolve()
    draft_dir = (draft_dir or (ROOT / "draft")).resolve()

    issues: list[str] = []
    current_env = compute_env_commit(ROOT)
    current_services_sha = objective_cache.compute_services_sha256(ROOT)
    current_stage2_sha = objective_cache.compute_stage2_pack_sha256(ROOT)
    current_scoring_hash = objective_cache.compute_scoring_hash(ROOT)

    if draft_dir.exists():
        leftovers = [
            p.relative_to(draft_dir).as_posix()
            for p in draft_dir.rglob("*")
            if p.is_file() and p.name != ".gitkeep"
        ]
        if leftovers:
            issues.append(f"draft/ 未清空，残留文件: {leftovers[:5]}")

    checked_runs = 0
    packed_run_hashes: dict[str, tuple[str, str, str]] = {}
    if runs_dir.exists():
        for rdir in sorted(runs_dir.iterdir()):
            proto_path = rdir / "protocol.json"
            if not rdir.is_dir() or not proto_path.is_file():
                continue
            checked_runs += 1
            proto = json.loads(proto_path.read_text(encoding="utf-8"))
            timing = proto.get("timing") or {}
            is_packed = (proto.get("status") == "packed") or bool(timing.get("end_iso"))
            cur_stage = int(proto.get("current_stage", 1))

            if proto.get("services_sha256") and proto["services_sha256"] != current_services_sha:
                issues.append(f"运行 {rdir.name} 检测到官方只读组件 src/services/ 被修改")

            if proto.get("stage2_pack_sha256") and proto["stage2_pack_sha256"] != current_stage2_sha:
                issues.append(f"运行 {rdir.name} 检测到官方只读演进包 src/stage2_pack/ 被修改")

            if not is_packed and proto.get("env_commit") and proto.get("env_commit") != current_env:
                issues.append(f"运行 {rdir.name} 的 env_commit 与当前评测脚本不一致")

            ws = rdir / "workspace"
            if ws.is_dir():
                for bad in ("评分.json", "result.json"):
                    if (ws / bad).exists():
                        issues.append(f"运行 {rdir.name}/workspace 内混入违禁文件 {bad}")
                if cur_stage < 2:
                    for s2f in STAGE2_MARKER_FILES:
                        if (ws / s2f).exists():
                            issues.append(f"运行 {rdir.name} 处于 Stage 1 却已提前混入 Stage 2 文件 {s2f}")

            s1_meta = proto.get("stage1_snapshot") or {}
            snap1 = rdir / "snapshots" / "stage1"
            if is_packed and (cur_stage < 2 or not snap1.is_dir() or not s1_meta.get("sha256")):
                issues.append(f"运行 {rdir.name} 已冻结但缺少完整的 Stage 1 归档快照")
            if s1_meta.get("sha256") and snap1.is_dir():
                actual_s1 = objective_cache.compute_workspace_sha256(snap1)
                if actual_s1 != s1_meta["sha256"]:
                    issues.append(f"运行 {rdir.name} 的 Stage 1 归档快照被篡改")

            if proto.get("code_sha256") and ws.is_dir():
                actual = objective_cache.compute_workspace_sha256(ws)
                if actual != proto["code_sha256"]:
                    issues.append(f"运行 {rdir.name} 在冻结 t1 后篡改了沙盒源码")

            if is_packed and snap1.is_dir() and ws.is_dir():
                try:
                    packed_run_hashes[rdir.name] = objective_cache.compute_deliverables_hash(rdir)
                except Exception:
                    pass

            score_path = rdir / "评分.json"
            if not is_packed and score_path.exists():
                issues.append(f"运行 {rdir.name} 未冻结打包却已存在 评分.json")
            elif is_packed and score_path.is_file() and rdir.name in packed_run_hashes:
                sc = json.loads(score_path.read_text(encoding="utf-8"))
                deliv_hash, s1_sha, ws_sha = packed_run_hashes[rdir.name]
                ok, reason = objective_cache.verify_objective_cache(
                    sc,
                    expected_stage1_sha256=s1_sha,
                    expected_code_sha256=ws_sha,
                    scoring_hash=current_scoring_hash,
                    deliverables_hash=deliv_hash,
                )
                if not ok and reason in ("tampered", "contains_blind_fields", "code_sha256_mismatch", "stage1_sha256_mismatch"):
                    issues.append(f"运行 {rdir.name}/评分.json 防篡改校验失败: {reason}")

    # 独立校验 leaderboard/objective-cache/ 内全部客观分缓存（不依赖 runs/ 是否存在）
    checked_caches = 0
    if cache_dir.is_dir():
        for cf in sorted(cache_dir.glob("*.json")):
            checked_caches += 1
            try:
                sc_c = json.loads(cf.read_text(encoding="utf-8"))
            except Exception as e:
                issues.append(f"客观分缓存 {cf.name} 不是合法 JSON: {e}")
                continue
            if not isinstance(sc_c, dict):
                issues.append(f"客观分缓存 {cf.name} 必须是 JSON object")
                continue
            if any(k in sc_c and sc_c[k] is not None for k in objective_cache.FORBIDDEN_BLIND_FIELDS):
                issues.append(f"客观分缓存 {cf.name} 混入盲评 D 层字段")
                continue
            if sc_c.get("finalized") is not True or not sc_c.get("scoring_hash") or not sc_c.get("deliverables_hash"):
                issues.append(f"客观分缓存 {cf.name} 缺少定稿标记或指纹字段")
                continue
            expected_att = objective_cache.compute_attestation(
                str(sc_c["scoring_hash"]),
                str(sc_c["deliverables_hash"]),
                sc_c,
            )
            if sc_c.get("attestation") != expected_att:
                issues.append(f"客观分缓存 {cf.name} 防篡改签名校验失败: tampered")
                continue
            if cf.stem in packed_run_hashes:
                deliv_hash, s1_sha, ws_sha = packed_run_hashes[cf.stem]
                ok_c, reason_c = objective_cache.verify_objective_cache(
                    sc_c,
                    expected_stage1_sha256=s1_sha,
                    expected_code_sha256=ws_sha,
                    scoring_hash=current_scoring_hash,
                    deliverables_hash=deliv_hash,
                )
                if not ok_c and reason_c in ("tampered", "contains_blind_fields", "code_sha256_mismatch", "stage1_sha256_mismatch"):
                    issues.append(f"客观分缓存 {cf.name} 防篡改校验失败: {reason_c}")

    checked_packs = 0
    v1_packs = 0
    v2_packs = 0
    map_by_pack: dict[str, dict] = {}
    if blind_maps_dir.exists():
        for mf in blind_maps_dir.glob("*.blind-map.json"):
            bm = json.loads(mf.read_text(encoding="utf-8"))
            if bm.get("pack_id"):
                map_by_pack[bm["pack_id"]] = bm

    if blind_dir.exists():
        for pdir in sorted(blind_dir.iterdir()):
            if not pdir.is_dir():
                continue
            all_files = [f for f in pdir.rglob("*") if f.is_file()]
            if not all_files:
                continue
            checked_packs += 1
            pid = pdir.name
            for req in ("OFFICIAL_LEVEL5_BASELINE.md", "RUBRIC.md", "pack.json"):
                if not (pdir / req).is_file():
                    issues.append(f"盲评包 {pid} 缺失 {req}")

            pack_meta: dict = {}
            pack_json_path = pdir / "pack.json"
            if pack_json_path.is_file():
                try:
                    pack_meta = json.loads(pack_json_path.read_text(encoding="utf-8"))
                except Exception as e:
                    issues.append(f"盲评包 {pid}/pack.json 解析失败: {e}")

            bm = map_by_pack.get(pid) or {}
            secrets_set = {str(x).strip() for x in (bm.get("model"), bm.get("model_id")) if x and len(str(x).strip()) >= 3}
            for cm in (bm.get("cases") or {}).values():
                if (cm or {}).get("run") and len(str(cm["run"]).strip()) >= 3:
                    secrets_set.add(str(cm["run"]).strip())

            is_v2 = (pack_meta.get("format_version") == "xiaonuo-pack-v2") or (pdir / "sealed").exists()
            if is_v2:
                v2_packs += 1
                _audit_sealed_zone(pdir, pid, pack_meta, secrets_set, issues)
            else:
                v1_packs += 1

            # 盲评可读区审计（排除 sealed/ 目录）
            for f in all_files:
                rel_parts = f.relative_to(pdir).parts
                if rel_parts and rel_parts[0] == "sealed":
                    continue
                if f.name in FORBIDDEN_BLIND_FILES or f.suffix.lower() in FORBIDDEN_BLIND_SUFFIXES:
                    issues.append(f"盲评包 {pid} 混入违禁文件: {f.relative_to(pdir)}")
                    continue
                txt = f.read_text(encoding="utf-8", errors="ignore")
                check_txt = re.sub(r"--judge-model\s+\S+", "", txt) if f.name == "SUBMIT.md" else txt
                for tok in secrets_set:
                    if re.search(re.escape(tok), check_txt, flags=re.IGNORECASE):
                        issues.append(f"盲评包 {pid}/{f.relative_to(pdir)} 泄露身份标识: {tok!r}")
                for kw in FORBIDDEN_SCORE_KEYWORDS:
                    if kw in txt:
                        issues.append(f"盲评包 {pid}/{f.relative_to(pdir)} 疑似混入客观分字段: {kw}")

    return {
        "ok": len(issues) == 0,
        "checked_runs": checked_runs,
        "checked_packs": checked_packs,
        "v1_packs": v1_packs,
        "v2_packs": v2_packs,
        "checked_caches": checked_caches,
        "services_sha256": current_services_sha[:16],
        "stage2_pack_sha256": current_stage2_sha[:16],
        "issues": issues,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs-dir", default=None)
    ap.add_argument("--blind-dir", default=None)
    ap.add_argument("--blind-maps-dir", default=None)
    ap.add_argument("--objective-cache-dir", "--cache-dir", dest="cache_dir", default=None)
    ap.add_argument("--draft-dir", default=None)
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    rep = audit_isolation(
        runs_dir=Path(args.runs_dir) if args.runs_dir else None,
        blind_dir=Path(args.blind_dir) if args.blind_dir else None,
        blind_maps_dir=Path(args.blind_maps_dir) if args.blind_maps_dir else None,
        cache_dir=Path(args.cache_dir) if args.cache_dir else None,
        draft_dir=Path(args.draft_dir) if args.draft_dir else None,
    )
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["ok"] or not args.strict else 1
    print(
        f"隔离与脱敏审计：运行目录 {rep['checked_runs']} 个，盲评包 {rep['checked_packs']} 个"
        f"（v2={rep['v2_packs']}, v1兼容={rep['v1_packs']}），客观缓存 {rep['checked_caches']} 份，"
        f"官方组件指纹 `{rep['services_sha256']}`。"
    )
    if rep["ok"]:
        print("OK：未发现篡改、官方组件改动、草稿残留或盲评泄密。")
        return 0
    for iss in rep["issues"]:
        print("  !! " + iss)
    return 1 if args.strict else 0


if __name__ == "__main__":
    raise SystemExit(main())
