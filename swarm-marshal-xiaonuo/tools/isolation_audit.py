#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全链路隔离、物理禁手、双区盲评脱敏与客观缓存防篡改审计工具（tools/isolation_audit.py）。

核查七项核心纪律：
1. draft/ 临时草稿目录是否已彻底清空；
2. 评测环境承诺 env_commit 与题目契约承诺 task_commit 是否一致（兼容跨平台 LF/CRLF）；
3. trace.jsonl 链式哈希是否完整无删改；
4. 主干沙盒 workspace/ 是否存在绕过 review_submission(APPROVE) 的非授权直写，以及打包冻结 t1 后 code_sha256 是否被改写；
5. 选手阶段未打包前是否违规预生成 评分.json，leaderboard/objective-cache/ 所有缓存是否不含盲评字段且签名防篡改合法；
6. 盲评可读区是否含法定参照样本、严禁模型真名/客观分关键词/禁止文件，v2 包 README.md 是否醒目禁止读取 sealed/；
7. 新 v2 包 sealed/ 封存区是否具备完整 manifest.json、隔离警告文件、脱敏 protocol.json、合法 token_usage.json、
   可还原 deliverables/（含完整哈希链与目录 SHA-256）、及脱敏 session/（零未脱敏模型真名泄露）；同时向后兼容既有 v1 盲评包。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.marshal.guardrails import verify_workspace_integrity  # noqa: E402
from src.marshal.state_store import verify_trace_chain  # noqa: E402
from src.scoring import objective_cache, sealed_bundle  # noqa: E402
from src.scoring.judge_pack import PACK_FORMAT_VERSION, compute_directory_sha256  # noqa: E402
from tools.start_run import (  # noqa: E402
    compute_env_commit,
    compute_env_commit_lf,
    compute_task_commit,
    compute_task_commit_lf,
    compute_workspace_sha256,
)

FORBIDDEN_BLIND_FILES = {"评分.json", "protocol.json", "trace.jsonl", "state.json", "token_usage.json"}
FORBIDDEN_BLIND_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm"}
FORBIDDEN_SCORE_KEYWORDS = (
    "A_outcome",
    "B_efficiency",
    "C_quality",
    "total_objective_70",
    "objective_digest",
    "endToEndMin",
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _audit_sealed_zone(
    *,
    pdir: Path,
    pid: str,
    pack_manifest: dict,
    secrets_to_check: set[str],
    issues: list[str],
) -> None:
    sealed_dir = pdir / "sealed"
    if not sealed_dir.is_dir():
        issues.append(f"v2 盲评包 {pid} 缺少 sealed/ 封存区目录")
        return

    warn_file = sealed_dir / "DO_NOT_READ_DURING_BLIND_REVIEW.txt"
    if not warn_file.is_file() or not warn_file.read_text(encoding="utf-8", errors="ignore").strip():
        issues.append(f"v2 盲评包 {pid}/sealed 缺少隔离警告文件 DO_NOT_READ_DURING_BLIND_REVIEW.txt")

    # 封存区内绝不允许混入评分文件
    for f in sealed_dir.rglob("评分.json"):
        if f.is_file():
            issues.append(f"v2 盲评包 {pid} 封存区混入违禁评分文件: {f.relative_to(pdir).as_posix()}")

    s_manifest_path = sealed_dir / "manifest.json"
    if not s_manifest_path.is_file():
        issues.append(f"v2 盲评包 {pid}/sealed 缺少 manifest.json")
        return

    try:
        sm = json.loads(s_manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 不是合法 JSON: {exc}")
        return

    if sm.get("format_version") != PACK_FORMAT_VERSION:
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json format_version 异常: {sm.get('format_version')}")
    if sm.get("pack_id") != pid:
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json pack_id 不一致: {sm.get('pack_id')}")
    if sm.get("blind_judge_forbidden") is not True:
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 缺少 blind_judge_forbidden=true 标记")

    pack_cids = [c.get("case_id") for c in (pack_manifest.get("cases") or []) if c.get("case_id")]
    sm_cases = {c.get("case_id"): c for c in (sm.get("cases") or []) if isinstance(c, dict) and c.get("case_id")}
    for cid in pack_cids:
        if cid not in sm_cases:
            issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 缺少 case 声明: {cid}")
            continue
        centry = sm_cases[cid]
        cdir = sealed_dir / "cases" / cid
        if not cdir.is_dir():
            issues.append(f"v2 盲评包 {pid}/sealed 缺少案例目录 cases/{cid}/")
            continue

        # 1) 脱敏 protocol.json 校验
        pfile = cdir / "protocol.json"
        if not pfile.is_file():
            issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid} 缺少 protocol.json")
        else:
            ptxt = pfile.read_text(encoding="utf-8", errors="ignore")
            try:
                pobj = json.loads(ptxt)
                if not isinstance(pobj, dict) or not pobj.get("timing") or not pobj.get("code_sha256"):
                    issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/protocol.json 缺少 timing 或 code_sha256")
            except Exception as exc:
                issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/protocol.json JSON 非法: {exc}")
            for st in secrets_to_check:
                if re.search(re.escape(st), ptxt, flags=re.IGNORECASE):
                    issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/protocol.json 泄露未脱敏模型标识: {st}")

        # 2) token_usage.json 校验
        tu_file = cdir / "token_usage.json"
        if not tu_file.is_file():
            issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid} 缺少 token_usage.json")
        else:
            try:
                tu_obj = json.loads(tu_file.read_text(encoding="utf-8"))
                if not isinstance(tu_obj, dict):
                    issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/token_usage.json 必须为 JSON object")
            except Exception as exc:
                issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/token_usage.json JSON 非法: {exc}")

        # 3) deliverables/ 完整性与哈希链校验（兼容去重压缩归档 bundle.tar.xz 与旧展开目录）
        deliv_dir = cdir / "deliverables"
        if not deliv_dir.is_dir():
            issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid} 缺少 deliverables/ 目录")
        else:
            bundle_file = sealed_bundle.bundle_path_in(deliv_dir)
            if bundle_file.is_file():
                b_ok, b_msg, b_manifest = sealed_bundle.verify_bundle(bundle_file)
                if not b_ok:
                    issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/deliverables/{bundle_file.name} 归档校验失败: {b_msg}")
                else:
                    b_entries = b_manifest.get("entries") or {}
                    if not any(k.startswith("workspace/") for k in b_entries):
                        issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/deliverables 归档缺少 workspace/")
                    for req in (".marshal_state/state.json", "trace.jsonl"):
                        if req not in b_entries:
                            issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/deliverables 归档缺少 {req}")
                    if "trace.jsonl" in b_entries:
                        with tempfile.TemporaryDirectory(prefix="sm_iso_tr_") as td_tr:
                            tr_tmp = Path(td_tr) / "trace.jsonl"
                            tr_tmp.write_bytes(sealed_bundle.read_bundle_bytes(bundle_file, "trace.jsonl"))
                            ok_tr, msg_tr, _ = verify_trace_chain(tr_tmp)
                            if not ok_tr:
                                issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/deliverables/trace.jsonl 哈希链校验失败: {msg_tr}")
            else:
                for req in ("workspace", ".marshal_state/state.json", "trace.jsonl"):
                    rp = deliv_dir / Path(req)
                    if req == "workspace":
                        if not rp.is_dir():
                            issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/deliverables 缺少 workspace/")
                    elif not rp.is_file():
                        issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/deliverables 缺少 {req}")
                if (deliv_dir / "trace.jsonl").is_file():
                    ok_tr, msg_tr, _ = verify_trace_chain(deliv_dir / "trace.jsonl")
                    if not ok_tr:
                        issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/deliverables/trace.jsonl 哈希链校验失败: {msg_tr}")
            expected_dsha = centry.get("deliverables_sha256")
            if expected_dsha:
                actual_dsha = compute_directory_sha256(deliv_dir)
                if actual_dsha != expected_dsha:
                    issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/deliverables SHA-256 与 manifest 不一致")

        # 4) session/ 完整性与脱敏校验
        sess_dir = cdir / "session"
        smeta_file = sess_dir / "session_meta.json"
        if not smeta_file.is_file():
            issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/session 缺少 session_meta.json")
        else:
            smeta_txt = smeta_file.read_text(encoding="utf-8", errors="ignore")
            for st in secrets_to_check:
                if re.search(re.escape(st), smeta_txt, flags=re.IGNORECASE):
                    issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/session/session_meta.json 泄露模型标识: {st}")
            try:
                smeta = json.loads(smeta_txt)
            except Exception as exc:
                issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/session/session_meta.json JSON 非法: {exc}")
                smeta = {}
            status = smeta.get("status")
            if status not in ("captured", "missing"):
                issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/session_meta.json status 非法: {status}")
            elif status == "captured":
                tname = smeta.get("transcript_file")
                tfile = (sess_dir / tname) if tname else None
                if not tfile or not tfile.is_file():
                    issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/session 缺少脱敏会话文件: {tname}")
                else:
                    if smeta.get("redacted_sha256") and _sha256_file(tfile) != smeta["redacted_sha256"]:
                        issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/session/{tname} SHA-256 校验失败")
                    t_txt = tfile.read_text(encoding="utf-8", errors="ignore")
                    for st in secrets_to_check:
                        if re.search(re.escape(st), t_txt, flags=re.IGNORECASE):
                            issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/session/{tname} 泄露未脱敏模型标识: {st}")
            elif status == "missing":
                if not str(smeta.get("warning") or "").strip():
                    issues.append(f"v2 盲评包 {pid}/sealed/cases/{cid}/session_meta.json status=missing 但缺少 warning 说明")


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
    objective_cache_dir = (objective_cache_dir or (blind_dir.parent / "objective-cache")).resolve()

    issues: list[str] = []
    valid_env_commits = {compute_env_commit(ROOT), compute_env_commit_lf(ROOT)}
    valid_task_commits = {compute_task_commit(ROOT), compute_task_commit_lf(ROOT)}

    # 1. draft/ 清空检查
    if draft_dir.exists():
        leftovers = [p.relative_to(draft_dir).as_posix() for p in draft_dir.rglob("*") if p.is_file() and p.name != ".gitkeep"]
        if leftovers:
            issues.append(f"draft/ 目录未清空，残留文件: {leftovers[:5]}")

    # 2. 逐个 run 核查
    checked_runs = 0
    proto_by_run: dict[str, tuple[dict, bool]] = {}
    if runs_dir.exists():
        for rdir in sorted(runs_dir.iterdir()):
            proto_path = rdir / "protocol.json"
            if not rdir.is_dir() or not proto_path.is_file():
                continue
            checked_runs += 1
            proto = json.loads(proto_path.read_text(encoding="utf-8"))
            is_packed = (proto.get("status") == "packed") or bool((proto.get("timing") or {}).get("end_iso"))
            proto_by_run[rdir.name] = (proto, is_packed)

            if not is_packed and proto.get("env_commit") and proto["env_commit"] not in valid_env_commits:
                issues.append(f"运行 {rdir.name}（进行中）的 env_commit 与当前仓库评分脚本哈希不一致")
            if proto.get("task_commit") and proto["task_commit"] not in valid_task_commits:
                issues.append(f"运行 {rdir.name} 的 task_commit 与当前题目契约不一致")

            ok_tr, msg_tr, _ = verify_trace_chain(rdir / "trace.jsonl")
            if not ok_tr:
                issues.append(f"运行 {rdir.name} 轨迹链校验失败: {msg_tr}")

            state_file = rdir / ".marshal_state" / "state.json"
            if state_file.is_file():
                state = json.loads(state_file.read_text(encoding="utf-8"))
                if state.get("tamper_detected"):
                    issues.append(f"运行 {rdir.name} 存在已记录的物理禁手篡改标记: {state.get('tamper_anomalies')}")
                ok_ws, ws_anom = verify_workspace_integrity(rdir / "workspace", state.get("trunk_manifest") or {})
                if not ok_ws:
                    issues.append(f"运行 {rdir.name} 主干 workspace 与调度账本不一致: {ws_anom}")

            if proto.get("code_sha256") and (rdir / "workspace").is_dir():
                live_sha = compute_workspace_sha256(rdir / "workspace")
                if live_sha != proto["code_sha256"]:
                    issues.append(f"运行 {rdir.name} 打包冻结 t1 后沙盒源码哈希被篡改")

            score_file = rdir / "评分.json"
            if not is_packed and score_file.exists():
                issues.append(f"运行 {rdir.name} 尚未 judge_pack 冻结却已存在 评分.json（严禁选手阶段私算官方得分）")
            elif is_packed and score_file.exists():
                sc_obj = json.loads(score_file.read_text(encoding="utf-8"))
                ok_sc, err_sc = objective_cache.verify_objective_record(sc_obj, proto=proto)
                if not ok_sc:
                    issues.append(f"运行 {rdir.name}/评分.json 校验失败: {err_sc}")

    # 3. 全面核查 leaderboard/objective-cache/（含离线凭包统分产生的独立缓存）
    checked_caches = 0
    if objective_cache_dir.exists():
        for cfile in sorted(objective_cache_dir.glob("*.json")):
            checked_caches += 1
            rname = cfile.stem
            if rname in proto_by_run:
                proto, is_packed = proto_by_run[rname]
                if not is_packed:
                    issues.append(f"运行 {rname} 尚未打包却已存在客观分缓存 {cfile.name}")
                    continue
            else:
                proto = None
            try:
                cobj = json.loads(cfile.read_text(encoding="utf-8"))
            except Exception as exc:
                issues.append(f"客观分缓存 {cfile.name} JSON 损坏: {exc}")
                continue
            scores = (cobj or {}).get("scores") if isinstance(cobj, dict) else None
            ok_c, err_c = objective_cache.verify_objective_record(scores, proto=proto)
            if not ok_c:
                issues.append(f"客观分缓存 {cfile.name} 校验失败: {err_c}")

    # 4. 盲评包双区审计（盲评可读区零泄密 + v2 sealed/ 封存区合规校验 + 历史 v1 包兼容）
    checked_packs = 0
    checked_v2_packs = 0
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

    if blind_dir.exists():
        for pdir in sorted(blind_dir.iterdir()):
            if not pdir.is_dir():
                continue
            all_files = [f for f in pdir.rglob("*") if f.is_file() and f.name != ".gitkeep"]
            if not all_files:
                continue
            checked_packs += 1
            pid = pdir.name

            pack_manifest: dict = {}
            pjson_path = pdir / "pack.json"
            if pjson_path.is_file():
                try:
                    pack_manifest = json.loads(pjson_path.read_text(encoding="utf-8"))
                except Exception as exc:
                    issues.append(f"盲评包 {pid}/pack.json JSON 损坏: {exc}")
            else:
                issues.append(f"盲评包 {pid} 缺少 pack.json")

            is_v2_pack = (pack_manifest.get("format_version") == PACK_FORMAT_VERSION) or (pdir / "sealed").is_dir()
            if is_v2_pack:
                checked_v2_packs += 1
            else:
                legacy_v1_packs += 1

            if not (pdir / "REFERENCE_LEVEL5.md").is_file():
                issues.append(f"盲评包 {pid} 缺少法定的官方 5 级参照样本 REFERENCE_LEVEL5.md")

            if is_v2_pack:
                readme_path = pdir / "README.md"
                if not readme_path.is_file():
                    issues.append(f"v2 盲评包 {pid} 缺少 README.md")
                else:
                    rtxt = readme_path.read_text(encoding="utf-8", errors="ignore")
                    if "sealed" not in rtxt.lower():
                        issues.append(f"v2 盲评包 {pid}/README.md 未包含严禁读取 sealed/ 目录的隔离声明")
                if pack_manifest.get("format_version") != PACK_FORMAT_VERSION:
                    issues.append(f"v2 盲评包 {pid}/pack.json 缺少 format_version={PACK_FORMAT_VERSION}")
                if pack_manifest.get("sealed_dir") != "sealed" or pack_manifest.get("sealed_manifest") != "sealed/manifest.json":
                    issues.append(f"v2 盲评包 {pid}/pack.json 缺少规范的 sealed_dir / sealed_manifest 声明")

            bm = map_by_pack.get(pid) or {}
            secrets_to_check: set[str] = set()
            for tok in (bm.get("model"), bm.get("model_id")):
                if tok and len(str(tok).strip()) >= 3:
                    secrets_to_check.add(str(tok).strip())
            for cm in (bm.get("cases") or {}).values():
                rn = (cm or {}).get("run")
                if rn and len(str(rn).strip()) >= 3:
                    secrets_to_check.add(str(rn).strip())

            # 4a. 审计盲评可读区（排除 sealed/）
            for f in all_files:
                rel_parts = f.relative_to(pdir).parts
                if rel_parts and rel_parts[0] == "sealed":
                    continue
                if f.name in FORBIDDEN_BLIND_FILES or f.suffix.lower() in FORBIDDEN_BLIND_SUFFIXES:
                    issues.append(f"盲评包 {pid} 盲评可读区混入违禁文件: {f.relative_to(pdir).as_posix()}")
                    continue
                txt = f.read_text(encoding="utf-8", errors="ignore")
                for kw in FORBIDDEN_SCORE_KEYWORDS:
                    if kw in txt:
                        issues.append(f"盲评包 {pid}/{f.name} 疑似泄露客观分字段: {kw}")
                for st in secrets_to_check:
                    if re.search(re.escape(st), txt, flags=re.IGNORECASE):
                        issues.append(f"盲评包 {pid}/{f.relative_to(pdir).as_posix()} 泄露被测统帅模型标识: {st}")

            # 4b. 审计 v2 sealed/ 封存区
            if is_v2_pack:
                _audit_sealed_zone(
                    pdir=pdir,
                    pid=pid,
                    pack_manifest=pack_manifest,
                    secrets_to_check=secrets_to_check,
                    issues=issues,
                )

    return {
        "ok": len(issues) == 0,
        "checked_runs": checked_runs,
        "checked_objective_caches": checked_caches,
        "checked_blind_packs": checked_packs,
        "checked_v2_sealed_packs": checked_v2_packs,
        "legacy_v1_packs": legacy_v1_packs,
        "issues": issues,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="执行全链路物理禁手、环境承诺、双区盲评脱敏与客观缓存防篡改审计")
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
    else:
        if rep["ok"]:
            print(
                f"[ISOLATION OK] 已核查 {rep['checked_runs']} 个运行目录、"
                f"{rep['checked_objective_caches']} 份客观分缓存、"
                f"{rep['checked_blind_packs']} 个盲评包"
                f"（v2双区={rep['checked_v2_sealed_packs']}，兼容旧v1={rep['legacy_v1_packs']}），零违规、零泄密。"
            )
        else:
            print(f"[ISOLATION VIOLATION] 发现 {len(rep['issues'])} 项隔离违规：")
            for it in rep["issues"]:
                print(f"  - {it}")
    return 0 if rep["ok"] or not args.strict else 1


if __name__ == "__main__":
    raise SystemExit(main())
