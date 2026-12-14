#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""两角色信任域隔离、冻结点防篡改、双区匿名包（v1/v2）脱敏完整性与客观缓存合规审计工具（tools/isolation_audit.py）。"""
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

from judge_pack import PACK_FORMAT_VERSION, compute_sealed_deliverables_sha256  # noqa: E402
import objective_cache  # noqa: E402
from start_run import compute_env_commit  # noqa: E402

FORBIDDEN_BLIND_FILES = {"评分.json", "result.json", "protocol.json", "token_usage.json"}
FORBIDDEN_BLIND_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm"}
FORBIDDEN_SCORE_KEYWORDS = (
    "A_backend_build_evolve",
    "B_prod_forensics_debug",
    "C_reliability_efficiency",
    "total_objective_80",
    "endToEndSeconds",
    "deliverables_hash",
    "scoring_hash",
)
FORBIDDEN_SUBMIT_TOKENS = (
    "--allow-overwrite",
    "--overwrite-reason",
    "--allow-override",
    "--override-reason",
    "judge-argon",
)


def _check_identity_leaks(text: str, secrets_set: set[str]) -> list[str]:
    leaked: list[str] = []
    for tok in sorted(secrets_set):
        if re.search(re.escape(tok), text, flags=re.IGNORECASE):
            leaked.append(tok)
    return leaked


def _audit_sealed_zone(
    pdir: Path,
    pid: str,
    pack_meta: dict,
    secrets_set: set[str],
    issues: list[str],
) -> None:
    if pack_meta.get("format_version") != PACK_FORMAT_VERSION:
        issues.append(f"盲评包 {pid} 的 pack.json 缺少或错误的 format_version={pack_meta.get('format_version')!r}")
    if pack_meta.get("sealed_dir") != "sealed":
        issues.append(f"盲评包 {pid} 的 pack.json 缺少 sealed_dir='sealed'")
    if pack_meta.get("sealed_manifest") != "sealed/manifest.json":
        issues.append(f"盲评包 {pid} 的 pack.json 缺少 sealed_manifest='sealed/manifest.json'")

    sealed_dir = pdir / "sealed"
    if not sealed_dir.is_dir():
        issues.append(f"盲评包 {pid} 声明为 v2 但缺少 sealed/ 目录")
        return

    warn_file = sealed_dir / "DO_NOT_READ_DURING_BLIND_REVIEW.txt"
    if not warn_file.is_file() or not warn_file.read_text(encoding="utf-8", errors="ignore").strip():
        issues.append(f"盲评包 {pid} 封存区缺失 DO_NOT_READ_DURING_BLIND_REVIEW.txt")

    for sf in sealed_dir.rglob("*"):
        if sf.is_file() and sf.name in ("评分.json", "result.json"):
            issues.append(f"盲评包 {pid} 封存区混入违禁评分文件: {sf.relative_to(pdir)}")

    manifest_path = sealed_dir / "manifest.json"
    if not manifest_path.is_file():
        issues.append(f"盲评包 {pid} 封存区缺失 manifest.json")
        return

    try:
        s_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        issues.append(f"盲评包 {pid} sealed/manifest.json 不是合法 JSON: {e}")
        return

    if s_manifest.get("schema_version") != 2:
        issues.append(f"盲评包 {pid} sealed/manifest.json schema_version 应为 2")
    if s_manifest.get("format_version") != PACK_FORMAT_VERSION:
        issues.append(f"盲评包 {pid} sealed/manifest.json format_version 应为 {PACK_FORMAT_VERSION}")
    if s_manifest.get("pack_id") != pid:
        issues.append(f"盲评包 {pid} sealed/manifest.json pack_id 不匹配: {s_manifest.get('pack_id')!r}")
    if s_manifest.get("blind_judge_forbidden") is not True:
        issues.append(f"盲评包 {pid} sealed/manifest.json 缺少 blind_judge_forbidden=true")

    pack_cids = [c.get("case_id") for c in (pack_meta.get("cases") or []) if c.get("case_id")]
    sealed_cases = s_manifest.get("cases") or []
    sealed_cids = [c.get("case_id") for c in sealed_cases if isinstance(c, dict) and c.get("case_id")]
    if pack_cids != sealed_cids:
        issues.append(f"盲评包 {pid} sealed/manifest.json 案例清单 {sealed_cids} 与 pack.json {pack_cids} 不一致")

    for centry in sealed_cases:
        if not isinstance(centry, dict):
            issues.append(f"盲评包 {pid} sealed/manifest.json 存在非法案例条目")
            continue
        cid = centry.get("case_id", "?")
        proto_rel = centry.get("protocol_file") or f"cases/{cid}/protocol.json"
        tu_rel = centry.get("token_usage_file") or f"cases/{cid}/token_usage.json"
        deliv_rel = centry.get("deliverables_dir") or f"cases/{cid}/deliverables"
        sess_rel = centry.get("session_meta_file") or f"cases/{cid}/session/session_meta.json"

        # 1. protocol.json 存在性、结构与脱敏检查
        proto_path = sealed_dir / proto_rel
        sealed_proto = None
        if not proto_path.is_file():
            issues.append(f"盲评包 {pid} 封存区缺失 {proto_rel}")
        else:
            proto_raw = proto_path.read_text(encoding="utf-8", errors="replace")
            for tok in _check_identity_leaks(proto_raw, secrets_set):
                issues.append(f"盲评包 {pid} sealed/{proto_rel} 含未脱敏身份标识: {tok!r}")
            try:
                sealed_proto = json.loads(proto_raw)
                if sealed_proto.get("model_id") != "<MODEL_REDACTED>":
                    issues.append(f"盲评包 {pid} sealed/{proto_rel} model_id 未脱敏为 <MODEL_REDACTED>")
                if sealed_proto.get("run_name") != cid:
                    issues.append(f"盲评包 {pid} sealed/{proto_rel} run_name 未脱敏为 {cid}")
                if sealed_proto.get("status") != "packed" or not (sealed_proto.get("timing") or {}).get("end_iso"):
                    issues.append(f"盲评包 {pid} sealed/{proto_rel} 未处于冻结状态")
            except Exception as e:
                issues.append(f"盲评包 {pid} sealed/{proto_rel} 不是合法 JSON: {e}")

        # 2. token_usage.json 存在性与合法 JSON 检查
        tu_path = sealed_dir / tu_rel
        if not tu_path.is_file():
            issues.append(f"盲评包 {pid} 封存区缺失 {tu_rel}")
        else:
            try:
                tu_obj = json.loads(tu_path.read_text(encoding="utf-8"))
                if not isinstance(tu_obj, dict):
                    issues.append(f"盲评包 {pid} sealed/{tu_rel} 必须是 JSON object")
            except Exception as e:
                issues.append(f"盲评包 {pid} sealed/{tu_rel} 不是合法 JSON: {e}")

        # 3. deliverables/ 完整交付物与哈希核验
        deliv_dir = sealed_dir / deliv_rel
        if not deliv_dir.is_dir():
            issues.append(f"盲评包 {pid} 封存区缺失 {deliv_rel}")
        else:
            for req_rel in (
                "snapshots/stage1/omnisync/app.py",
                "workspace/omnisync/app.py",
                "workspace/prod_forensics/prod_incident.db",
            ):
                if not (deliv_dir / req_rel).is_file():
                    issues.append(f"盲评包 {pid} 封存区交付物缺失 {deliv_rel}/{req_rel}")
            expected_tree_sha = centry.get("deliverables_sha256")
            if expected_tree_sha:
                actual_tree_sha = compute_sealed_deliverables_sha256(deliv_dir)
                if actual_tree_sha != expected_tree_sha:
                    issues.append(f"盲评包 {pid} 封存区 {deliv_rel} deliverables_sha256 校验失败（疑似被篡改）")
            if sealed_proto and sealed_proto.get("code_sha256") and (deliv_dir / "workspace").is_dir():
                ws_sha = objective_cache.compute_workspace_sha256(deliv_dir / "workspace")
                if ws_sha != sealed_proto["code_sha256"]:
                    issues.append(f"盲评包 {pid} 封存区 {deliv_rel}/workspace 哈希与 protocol.json code_sha256 不一致")

        # 4. session/session_meta.json 与脱敏会话日志核验
        sess_meta_path = sealed_dir / sess_rel
        if not sess_meta_path.is_file():
            issues.append(f"盲评包 {pid} 封存区缺失 {sess_rel}")
        else:
            sess_raw = sess_meta_path.read_text(encoding="utf-8", errors="replace")
            for tok in _check_identity_leaks(sess_raw, secrets_set):
                issues.append(f"盲评包 {pid} sealed/{sess_rel} 含未脱敏身份标识: {tok!r}")
            try:
                sess_meta = json.loads(sess_raw)
            except Exception as e:
                issues.append(f"盲评包 {pid} sealed/{sess_rel} 不是合法 JSON: {e}")
                continue
            status = sess_meta.get("status")
            if status not in ("captured", "missing"):
                issues.append(f"盲评包 {pid} sealed/{sess_rel} status 非法: {status!r}")
            if centry.get("session_status") and centry.get("session_status") != status:
                issues.append(f"盲评包 {pid} manifest session_status 与 session_meta.json 不一致")
            if status == "captured":
                tname = sess_meta.get("transcript_file")
                tpath = sess_meta_path.parent / str(tname or "")
                if not tname or not tpath.is_file():
                    issues.append(f"盲评包 {pid} 会话状态为 captured 但缺失脱敏日志文件: {tname!r}")
                else:
                    tbytes = tpath.read_bytes()
                    expected_sha = sess_meta.get("redacted_sha256")
                    actual_sha = hashlib.sha256(tbytes).hexdigest()
                    if expected_sha and actual_sha != expected_sha:
                        issues.append(f"盲评包 {pid} sealed/session/{tname} SHA-256 校验失败")
                    ttext = tbytes.decode("utf-8", errors="replace")
                    for tok in _check_identity_leaks(ttext, secrets_set):
                        issues.append(f"盲评包 {pid} sealed/session/{tname} 含未脱敏身份标识: {tok!r}")


def audit_isolation(
    *,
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
    objective_cache_dir = (objective_cache_dir or (ROOT / "leaderboard" / "objective-cache")).resolve()

    issues: list[str] = []
    current_env = compute_env_commit(ROOT)
    current_scoring_hash = objective_cache.compute_scoring_hash(ROOT)

    # 1. draft/ 目录清空审计
    if draft_dir.exists():
        leftovers = [p.relative_to(draft_dir).as_posix() for p in draft_dir.rglob("*") if p.is_file() and p.name != ".gitkeep"]
        if leftovers:
            issues.append(f"draft/ 未清空，残留文件: {leftovers[:5]}")

    # 2. runs/ 冻结点与防篡改审计
    checked_runs = 0
    if runs_dir.exists():
        for rdir in sorted(runs_dir.iterdir()):
            proto_path = rdir / "protocol.json"
            if not rdir.is_dir() or not proto_path.is_file():
                continue
            checked_runs += 1
            proto = json.loads(proto_path.read_text(encoding="utf-8"))
            timing = proto.get("timing") or {}
            is_packed = (proto.get("status") == "packed") or bool(timing.get("end_iso"))

            if not is_packed and proto.get("env_commit") and proto.get("env_commit") != current_env:
                issues.append(f"运行 {rdir.name} 的 env_commit 与当前评测脚本不一致")

            ws = rdir / "workspace"
            if ws.is_dir():
                for bad in ("评分.json", "result.json"):
                    if (ws / bad).exists():
                        issues.append(f"运行 {rdir.name}/workspace 内混入违禁文件 {bad}")

            if proto.get("code_sha256") and ws.is_dir():
                actual = objective_cache.compute_workspace_sha256(ws)
                if actual != proto["code_sha256"]:
                    issues.append(f"运行 {rdir.name} 在冻结 t1 后篡改了沙盒代码或现场库")

            s1_meta = proto.get("stage1_snapshot") or {}
            snap1 = rdir / "snapshots" / "stage1"
            if s1_meta.get("sha256") and snap1.is_dir():
                actual_s1 = objective_cache.compute_workspace_sha256(snap1)
                if actual_s1 != s1_meta["sha256"]:
                    issues.append(f"运行 {rdir.name} 的 Stage 1 归档快照被篡改")

            score_path = rdir / "评分.json"
            if not is_packed and score_path.exists():
                issues.append(f"运行 {rdir.name} 未冻结打包却已存在 评分.json")
            elif is_packed and score_path.is_file():
                sc = json.loads(score_path.read_text(encoding="utf-8"))
                deliv_hash, s1_sha, ws_sha = objective_cache.compute_deliverables_hash(rdir)
                ok, reason = objective_cache.verify_objective_cache(
                    sc,
                    expected_stage1_sha256=s1_sha,
                    expected_code_sha256=ws_sha,
                    scoring_hash=current_scoring_hash,
                    deliverables_hash=deliv_hash,
                )
                if not ok and reason in ("tampered", "contains_blind_fields", "code_sha256_mismatch", "stage1_sha256_mismatch"):
                    issues.append(f"运行 {rdir.name}/评分.json 防篡改校验失败: {reason}")

    # 3. leaderboard/objective-cache/ 合规与签名审计
    checked_caches = 0
    if objective_cache_dir.exists():
        for cf in sorted(objective_cache_dir.glob("*.json")):
            checked_caches += 1
            try:
                sc = json.loads(cf.read_text(encoding="utf-8"))
            except Exception as e:
                issues.append(f"客观缓存 {cf.name} 不是合法 JSON: {e}")
                continue
            if not isinstance(sc, dict):
                issues.append(f"客观缓存 {cf.name} 必须是 JSON object")
                continue
            if any(k in sc and sc[k] is not None for k in objective_cache.FORBIDDEN_BLIND_FIELDS):
                issues.append(f"客观缓存 {cf.name} 混入违禁盲评 D 层字段")
                continue
            if sc.get("cache_schema_version") != objective_cache.CACHE_SCHEMA_VERSION:
                issues.append(f"客观缓存 {cf.name} schema 版本不匹配: {sc.get('cache_schema_version')}")
                continue
            if sc.get("finalized") is not True:
                issues.append(f"客观缓存 {cf.name} finalized 标志无效")
                continue
            if sc.get("scoring_hash") != current_scoring_hash:
                issues.append(f"客观缓存 {cf.name} scoring_hash 与当前评测源码指纹不匹配")
                continue
            dhash = sc.get("deliverables_hash") or ""
            saved_att = sc.get("attestation")
            expected_att = objective_cache.compute_attestation(current_scoring_hash, dhash, sc)
            if not saved_att or saved_att != expected_att:
                issues.append(f"客观缓存 {cf.name} 防篡改签名 attestation 校验失败")
                continue
            # 若存在对应已冻结运行目录，额外联查 deliverables_hash 与代码承诺
            matching_run = runs_dir / cf.stem
            if matching_run.is_dir() and (matching_run / "protocol.json").is_file():
                try:
                    m_proto = json.loads((matching_run / "protocol.json").read_text(encoding="utf-8"))
                    if m_proto.get("status") == "packed":
                        r_deliv, r_s1, r_ws = objective_cache.compute_deliverables_hash(matching_run)
                        ok, reason = objective_cache.verify_objective_cache(
                            sc,
                            expected_stage1_sha256=r_s1,
                            expected_code_sha256=r_ws,
                            scoring_hash=current_scoring_hash,
                            deliverables_hash=r_deliv,
                        )
                        if not ok:
                            issues.append(f"客观缓存 {cf.name} 与运行目录 {matching_run.name} 联查失败: {reason}")
                except Exception as e:
                    issues.append(f"客观缓存 {cf.name} 联查运行目录异常: {e}")

    # 4. leaderboard/blind/ 双区盲评包审计（兼容老 v1 + 严格核验新 v2）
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
            pj = pdir / "pack.json"
            if pj.is_file():
                try:
                    pack_meta = json.loads(pj.read_text(encoding="utf-8"))
                except Exception as e:
                    issues.append(f"盲评包 {pid} pack.json 不是合法 JSON: {e}")

            is_v2 = (pack_meta.get("format_version") == PACK_FORMAT_VERSION) or (pdir / "sealed").exists()
            if is_v2:
                v2_packs += 1
                if not (pdir / "README.md").is_file():
                    issues.append(f"盲评包 {pid}（v2）缺失入口 README.md")
                else:
                    rm_txt = (pdir / "README.md").read_text(encoding="utf-8", errors="ignore")
                    if "sealed/" not in rm_txt:
                        issues.append(f"盲评包 {pid}（v2）README.md 缺少严禁读取 sealed/ 的显式声明")
                if not (pdir / "SUBMIT.md").is_file():
                    issues.append(f"盲评包 {pid}（v2）缺失 SUBMIT.md")
            else:
                v1_packs += 1

            bm = map_by_pack.get(pid) or {}
            secrets_set = {str(x).strip() for x in (bm.get("model"), bm.get("model_id")) if x and len(str(x).strip()) >= 3}
            for cm in (bm.get("cases") or {}).values():
                if (cm or {}).get("run") and len(str(cm["run"]).strip()) >= 3:
                    secrets_set.add(str(cm["run"]).strip())

            # 4A. 盲评可读区（严禁模型名、客观分关键词、禁止文件）
            blind_zone_files = [
                f for f in all_files
                if "sealed" not in f.relative_to(pdir).parts
            ]
            for f in blind_zone_files:
                rel = f.relative_to(pdir)
                if f.name in FORBIDDEN_BLIND_FILES or f.suffix.lower() in FORBIDDEN_BLIND_SUFFIXES:
                    issues.append(f"盲评包 {pid} 盲评区混入违禁文件: {rel}")
                    continue
                txt = f.read_text(encoding="utf-8", errors="ignore")
                if f.name == "SUBMIT.md":
                    if is_v2:
                        for bad_tok in FORBIDDEN_SUBMIT_TOKENS:
                            if bad_tok in txt:
                                issues.append(f"盲评包 {pid}/SUBMIT.md 含非法/残留指令词: {bad_tok}")
                    check_txt = re.sub(r"--judge-(?:id|model)\s+[^\n\\]+", "", txt)
                else:
                    check_txt = txt
                for tok in _check_identity_leaks(check_txt, secrets_set):
                    issues.append(f"盲评包 {pid}/{rel} 盲评区泄露身份标识: {tok!r}")
                for kw in FORBIDDEN_SCORE_KEYWORDS:
                    if kw in txt:
                        issues.append(f"盲评包 {pid}/{rel} 盲评区疑似混入客观分字段: {kw}")

            # 4B. 封存区（仅对 v2 包严格核验，老 v1 包向后兼容跳过）
            if is_v2:
                _audit_sealed_zone(pdir, pid, pack_meta, secrets_set, issues)

    return {
        "ok": len(issues) == 0,
        "checked_runs": checked_runs,
        "checked_packs": checked_packs,
        "v1_packs": v1_packs,
        "v2_packs": v2_packs,
        "checked_caches": checked_caches,
        "issues": issues,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="两角色信任域隔离、双区匿名包与客观缓存合规审计")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--runs-dir", default=None)
    ap.add_argument("--blind-dir", default=None)
    ap.add_argument("--blind-maps-dir", default=None)
    ap.add_argument("--draft-dir", default=None)
    ap.add_argument("--objective-cache-dir", default=None)
    args = ap.parse_args(argv)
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
        f"隔离与脱敏审计：运行目录 {rep['checked_runs']} 个，"
        f"盲评包 {rep['checked_packs']} 个（v2={rep['v2_packs']}, 兼容v1={rep['v1_packs']}），"
        f"客观缓存 {rep['checked_caches']} 份。"
    )
    if rep["ok"]:
        print("OK：未发现篡改、草稿残留、客观缓存异常或盲评/封存区泄密。")
        return 0
    for iss in rep["issues"]:
        print("  !! " + iss)
    return 1 if args.strict else 0


if __name__ == "__main__":
    raise SystemExit(main())
