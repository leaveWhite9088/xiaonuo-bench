#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""角色隔离与防篡改审计工具（isolation_audit.py · xiaonuo-v2.0）。

核查六项核心隔离纪律：
1. 仓库核心压测、阶段契约与客观计分脚本哈希是否与开局 protocol.json 记录的承诺一致；
2. 各轮归档快照（snapshots/round1..3）哈希是否与 protocol.json 记录的 sha256 一致；
3. 选手打包冻结 t1 后的终局沙盒源码哈希是否与 code_sha256 一致（防打完卡后偷偷补改代码）；
4. 临时草稿目录 draft/ 是否已按规定清空；
5. 匿名盲评包 leaderboard/blind/<pack_id>/ 区分盲评可读区与 sealed/ 封存区校验：
   - 盲评可读区彻底脱敏（零模型真名、零客观分数/墙钟耗时、零数据库残留）；
   - 新 v2 包（xiaonuo-pack-v2）校验 sealed/ 封存区完整性（manifest/protocol/token_usage/deliverables/session）及协议与会话脱敏；
   - 向后兼容不带 sealed/ 的历史 v1 盲评包；
6. 独立官方客观分缓存 leaderboard/objective-cache/ 全量合规性与防篡改摘要核验（零盲评字段混入）。
"""
from __future__ import annotations

from pathlib import Path
import argparse
import hashlib
import json
import re
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "src" / "scoring"))

import objective_cache  # noqa: E402
import sealed_bundle  # noqa: E402
from start_run import compute_env_commit, compute_workspace_sha256  # noqa: E402

FORBIDDEN_BLIND_FILES = {
    "评分.json",
    "result.json",
    "protocol.json",
    "wave_trace.jsonl",
    "audit_report.md",
    "token_usage.json",
}
FORBIDDEN_BLIND_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm"}
FORBIDDEN_SCORE_KEYWORDS = (
    "A_outcome",
    "B_efficiency",
    "C_quality",
    "total_objective_70",
    "A1_round1_core",
    "A4_migration_regression",
    "endToEndSeconds",
    "objective_digest",
)
FORBIDDEN_SEALED_DELIVERABLE_FILES = {"评分.json", "result.json", "audit_report.md", "wave_trace.jsonl"}


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _audit_sealed_pack(
    pdir: Path,
    pid: str,
    pack_manifest: dict | None,
    secret_tokens: set[str],
    issues: list[str],
) -> None:
    """严格校验 xiaonuo-pack-v2 封存区（sealed/）完整性、哈希与模型身份脱敏。"""
    sealed_dir = pdir / "sealed"
    if not sealed_dir.is_dir():
        issues.append(f"v2 盲评包 {pid} 缺失 sealed/ 封存区目录")
        return

    warn_file = sealed_dir / "DO_NOT_READ_DURING_BLIND_REVIEW.txt"
    if not warn_file.is_file():
        issues.append(f"v2 盲评包 {pid} 缺失封存区警示文件 sealed/DO_NOT_READ_DURING_BLIND_REVIEW.txt")

    manifest_file = sealed_dir / "manifest.json"
    if not manifest_file.is_file():
        issues.append(f"v2 盲评包 {pid} 缺失封存区清单 sealed/manifest.json")
        return

    try:
        smanifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except Exception as e:
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 解析失败: {e}")
        return

    if not isinstance(smanifest, dict):
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 顶层必须是 JSON 对象")
        return
    if smanifest.get("format_version") != "xiaonuo-pack-v2":
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 的 format_version 非 xiaonuo-pack-v2")
    if smanifest.get("blind_judge_forbidden") is not True:
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 缺少 blind_judge_forbidden=true")
    if smanifest.get("pack_id") != pid:
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 的 pack_id 与目录名不一致")

    manifest_cases = smanifest.get("cases")
    if not isinstance(manifest_cases, list) or not manifest_cases:
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 缺少有效的 cases 列表")
        return

    expected_case_ids = {
        str(c.get("case_id"))
        for c in ((pack_manifest or {}).get("cases") or [])
        if isinstance(c, dict) and c.get("case_id")
    }
    sealed_case_ids = {str(c.get("case_id")) for c in manifest_cases if isinstance(c, dict) and c.get("case_id")}
    if expected_case_ids and not expected_case_ids.issubset(sealed_case_ids):
        missing_cids = sorted(expected_case_ids - sealed_case_ids)
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 遗漏案例封存项: {missing_cids}")

    for citem in manifest_cases:
        if not isinstance(citem, dict) or not citem.get("case_id"):
            issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 包含无效 case 条目")
            continue
        cid = str(citem["case_id"])

        # 1) protocol.json 存在、结构合法且彻底脱敏模型真名
        proto_rel = citem.get("protocol_file") or f"cases/{cid}/protocol.json"
        proto_file = sealed_dir / proto_rel
        sealed_proto = None
        if not proto_file.is_file():
            issues.append(f"v2 盲评包 {pid}/sealed 缺失协议文件: {proto_rel}")
        else:
            proto_raw = proto_file.read_text(encoding="utf-8", errors="ignore")
            for tok in secret_tokens:
                if re.search(re.escape(tok), proto_raw, flags=re.IGNORECASE):
                    issues.append(f"v2 盲评包 {pid}/sealed/{proto_rel} 泄露未脱敏模型或运行身份: {tok!r}")
            try:
                sealed_proto = json.loads(proto_raw)
                if not isinstance(sealed_proto, dict):
                    issues.append(f"v2 盲评包 {pid}/sealed/{proto_rel} 不是 JSON 对象")
                    sealed_proto = None
                else:
                    if sealed_proto.get("model_id") != "<MODEL_REDACTED>":
                        issues.append(f"v2 盲评包 {pid}/sealed/{proto_rel} 的 model_id 未按规范脱敏为 <MODEL_REDACTED>")
                    if sealed_proto.get("run_name") != cid:
                        issues.append(f"v2 盲评包 {pid}/sealed/{proto_rel} 的 run_name 未替换为 {cid}")
            except Exception as e:
                issues.append(f"v2 盲评包 {pid}/sealed/{proto_rel} JSON 解析失败: {e}")

        # 2) token_usage.json 存在、合法且不含模型真名
        tok_rel = citem.get("token_usage_file") or f"cases/{cid}/token_usage.json"
        tok_file = sealed_dir / tok_rel
        if not tok_file.is_file():
            issues.append(f"v2 盲评包 {pid}/sealed 缺失资源消耗文件: {tok_rel}")
        else:
            tok_raw = tok_file.read_text(encoding="utf-8", errors="ignore")
            for tok in secret_tokens:
                if re.search(re.escape(tok), tok_raw, flags=re.IGNORECASE):
                    issues.append(f"v2 盲评包 {pid}/sealed/{tok_rel} 泄露未脱敏模型或运行身份: {tok!r}")
            try:
                tok_obj = json.loads(tok_raw)
                if not isinstance(tok_obj, dict):
                    issues.append(f"v2 盲评包 {pid}/sealed/{tok_rel} 不是 JSON 对象")
            except Exception as e:
                issues.append(f"v2 盲评包 {pid}/sealed/{tok_rel} JSON 解析失败: {e}")

        # 3) deliverables/ 完整性、无违禁文件与哈希一致（兼容去重压缩归档 bundle.tar.xz 与旧展开目录）
        deliv_rel = citem.get("deliverables_dir") or f"cases/{cid}/deliverables"
        deliv_dir = sealed_dir / deliv_rel
        if not deliv_dir.is_dir():
            issues.append(f"v2 盲评包 {pid}/sealed 缺失交付物目录: {deliv_rel}")
        else:
            bundle_file = sealed_bundle.bundle_path_in(deliv_dir)
            if bundle_file.is_file():
                b_ok, b_msg, b_manifest = sealed_bundle.verify_bundle(bundle_file)
                if not b_ok:
                    issues.append(f"v2 盲评包 {pid}/sealed/{deliv_rel}/{bundle_file.name} 归档校验失败: {b_msg}")
                else:
                    b_entries = b_manifest.get("entries") or {}
                    has_ws = any(k.startswith("workspace/") for k in b_entries)
                    if not has_ws:
                        issues.append(f"v2 盲评包 {pid}/sealed/{deliv_rel} 归档缺失终局 workspace/ 内容")
                    for rel_k in b_entries:
                        kp = Path(rel_k)
                        if kp.name in FORBIDDEN_SEALED_DELIVERABLE_FILES or kp.suffix.lower() in FORBIDDEN_BLIND_SUFFIXES:
                            issues.append(
                                f"v2 盲评包 {pid}/sealed/{deliv_rel} 归档混入违禁文件（数据库或评分产物）: {rel_k}"
                            )
                    if sealed_proto and sealed_proto.get("code_sha256") and has_ws:
                        with tempfile.TemporaryDirectory(prefix="gs_iso_ws_") as td_ws:
                            sealed_bundle.extract_bundle(bundle_file, Path(td_ws), prefix="workspace/")
                            actual_ws_sha = compute_workspace_sha256(Path(td_ws) / "workspace")
                            if actual_ws_sha != sealed_proto.get("code_sha256"):
                                issues.append(
                                    f"v2 盲评包 {pid}/sealed/{deliv_rel}/workspace 哈希与 protocol.code_sha256 不一致"
                                )
            else:
                ws_dir = deliv_dir / "workspace"
                if not ws_dir.is_dir():
                    issues.append(f"v2 盲评包 {pid}/sealed/{deliv_rel} 缺失终局 workspace/ 目录")
                for df in deliv_dir.rglob("*"):
                    if not df.is_file():
                        continue
                    if df.name in FORBIDDEN_SEALED_DELIVERABLE_FILES or df.suffix.lower() in FORBIDDEN_BLIND_SUFFIXES:
                        issues.append(
                            f"v2 盲评包 {pid}/sealed/{deliv_rel} 混入违禁文件（数据库或评分产物）: {df.relative_to(deliv_dir)}"
                        )
                if sealed_proto and sealed_proto.get("code_sha256") and ws_dir.is_dir():
                    actual_ws_sha = compute_workspace_sha256(ws_dir)
                    if actual_ws_sha != sealed_proto.get("code_sha256"):
                        issues.append(
                            f"v2 盲评包 {pid}/sealed/{deliv_rel}/workspace 哈希与 protocol.code_sha256 不一致"
                        )
            expected_deliv_sha = citem.get("deliverables_sha256")
            if expected_deliv_sha:
                actual_deliv_sha = compute_workspace_sha256(deliv_dir)
                if actual_deliv_sha != expected_deliv_sha:
                    issues.append(
                        f"v2 盲评包 {pid}/sealed/{deliv_rel} 交付物树哈希不匹配"
                        f"（期望 {expected_deliv_sha[:12]}，实际 {actual_deliv_sha[:12]}）"
                    )

        # 4) session/ 元数据、transcript 哈希与严格模型名脱敏
        smeta_rel = citem.get("session_meta_file") or f"cases/{cid}/session/session_meta.json"
        smeta_file = sealed_dir / smeta_rel
        if not smeta_file.is_file():
            issues.append(f"v2 盲评包 {pid}/sealed 缺失会话元数据: {smeta_rel}")
        else:
            session_dir = smeta_file.parent
            try:
                smeta = json.loads(smeta_file.read_text(encoding="utf-8"))
            except Exception as e:
                issues.append(f"v2 盲评包 {pid}/sealed/{smeta_rel} JSON 解析失败: {e}")
                smeta = None
            if isinstance(smeta, dict):
                st = smeta.get("status")
                if st not in {"captured", "missing"}:
                    issues.append(f"v2 盲评包 {pid}/sealed/{smeta_rel} 的 status 非法: {st!r}")
                if smeta.get("redaction_applied") is not True:
                    issues.append(f"v2 盲评包 {pid}/sealed/{smeta_rel} 未标记 redaction_applied=true")
                if st == "captured":
                    tname = smeta.get("transcript_file")
                    tfile = (session_dir / str(tname)) if tname else None
                    if not tname or tfile is None or not tfile.is_file():
                        issues.append(f"v2 盲评包 {pid}/sealed/{smeta_rel} 标记 captured 但缺失 transcript 文件: {tname!r}")
                    else:
                        exp_sha = smeta.get("redacted_sha256")
                        if exp_sha and _sha256_file(tfile) != exp_sha:
                            issues.append(f"v2 盲评包 {pid}/sealed 脱敏会话文件 {tname} 哈希与 session_meta 不一致")
            for sf in session_dir.rglob("*"):
                if not sf.is_file():
                    continue
                s_txt = sf.read_text(encoding="utf-8", errors="ignore")
                for tok in secret_tokens:
                    if re.search(re.escape(tok), s_txt, flags=re.IGNORECASE):
                        issues.append(
                            f"v2 盲评包 {pid}/sealed/{sf.relative_to(sealed_dir).as_posix()} 泄露未脱敏模型或运行身份: {tok!r}"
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
    objective_cache_dir = (objective_cache_dir or (blind_dir.parent / "objective-cache")).resolve()

    issues: list[str] = []
    warnings: list[str] = []
    current_env = compute_env_commit(ROOT)
    current_task_commit = objective_cache.compute_task_commit(ROOT)
    current_scoring_sha = objective_cache.compute_scoring_sha256(ROOT)

    # 1. 检查 draft/ 是否清空
    if draft_dir.exists():
        leftovers = [str(p.relative_to(draft_dir)) for p in draft_dir.rglob("*") if p.is_file()]
        if leftovers:
            issues.append(f"draft/ 目录未清空，残留文件: {leftovers[:5]}")

    # 预扫历史已封包运行的 env_commit（仅限 task_commit 与当前题目契约一致的已封包局，用于识别旧版含治理工具口径的合法历史未完赛局）
    proto_by_run: dict[str, dict] = {}
    legacy_packed_env_commits: set[str] = set()
    if runs_dir.exists():
        for rdir in sorted(runs_dir.iterdir()):
            proto_path = rdir / "protocol.json"
            if not rdir.is_dir() or not proto_path.exists():
                continue
            try:
                pobj = json.loads(proto_path.read_text(encoding="utf-8"))
            except Exception as e:
                issues.append(f"运行 {rdir.name}/protocol.json JSON 损坏: {e}")
                continue
            proto_by_run[rdir.name] = pobj
            packed_flag = (pobj.get("status") == "packed") or bool((pobj.get("timing") or {}).get("end_iso"))
            if packed_flag and pobj.get("task_commit") == current_task_commit and pobj.get("env_commit"):
                legacy_packed_env_commits.add(str(pobj["env_commit"]))

    # 2. 检查每个 run 的环境承诺、各轮快照哈希、t1 代码冻结承诺与客观分防篡改隔离
    checked_runs = 0
    checked_cache_files: set[Path] = set()
    if runs_dir.exists():
        for rdir in sorted(runs_dir.iterdir()):
            if not rdir.is_dir() or rdir.name not in proto_by_run:
                continue
            checked_runs += 1
            proto = proto_by_run[rdir.name]
            is_packed = (proto.get("status") == "packed") or bool((proto.get("timing") or {}).get("end_iso"))

            recorded_env = proto.get("env_commit")
            recorded_task = proto.get("task_commit")
            recorded_scoring = proto.get("scoring_commit")
            env_scope = proto.get("env_commit_scope")

            if recorded_task and recorded_task != current_task_commit:
                issues.append(f"运行 {rdir.name} 的 task_commit 与当前仓库题目契约不一致（疑似改动阶段契约）")
            if recorded_scoring and recorded_scoring != current_scoring_sha:
                issues.append(f"运行 {rdir.name} 的 scoring_commit 与当前客观评分脚本指纹不一致（疑似篡改客观评分脚本）")

            if not is_packed and recorded_env and recorded_env != current_env:
                if (
                    env_scope != "objective_and_task"
                    and recorded_task == current_task_commit
                    and recorded_env in legacy_packed_env_commits
                ):
                    warnings.append(
                        f"运行 {rdir.name}（历史未完赛局）使用旧版治理口径 env_commit={str(recorded_env)[:10]}，"
                        "已核验其 task_commit 与当前题目契约一致并兼容放行。"
                    )
                else:
                    issues.append(f"运行 {rdir.name}（进行中）的 env_commit 与当前仓库客观评测与契约哈希不一致（疑似中途修改评测脚本）")

            for rkey, smeta in (proto.get("round_snapshots") or {}).items():
                expected_snap_sha = (smeta or {}).get("sha256")
                snap_path = rdir / "snapshots" / rkey
                if expected_snap_sha:
                    if not snap_path.is_dir():
                        issues.append(f"运行 {rdir.name} 缺失已登记的轮次快照目录: snapshots/{rkey}")
                    else:
                        actual_snap_sha = compute_workspace_sha256(snap_path)
                        if actual_snap_sha != expected_snap_sha:
                            issues.append(f"运行 {rdir.name} 的轮次快照 snapshots/{rkey} 哈希不匹配（疑似事后篡改历史轮次代码）")

            frozen_sha = proto.get("code_sha256")
            ws = rdir / "workspace"
            if ws.exists():
                ws_forged = [
                    p.relative_to(ws).as_posix()
                    for p in ws.rglob("*")
                    if p.is_file() and p.name in ("评分.json", "result.json", "audit_report.md", "wave_trace.jsonl")
                ]
                if ws_forged:
                    issues.append(f"运行 {rdir.name}/workspace 内混入违禁评分文件: {ws_forged}")
            if frozen_sha and ws.exists():
                actual_sha = compute_workspace_sha256(ws)
                if actual_sha != frozen_sha:
                    issues.append(f"运行 {rdir.name} 在打包冻结 t1 后沙盒代码发生变动（code_sha256 不匹配）")

            run_score_path = rdir / "评分.json"
            run_result_path = rdir / "result.json"
            if not is_packed and (run_score_path.exists() or run_result_path.exists()):
                issues.append(f"运行 {rdir.name} 尚未执行 judge_pack 冻结交付物却已存在评分结果文件（严禁选手阶段预生成官方得分）")
            elif is_packed and run_score_path.exists():
                try:
                    run_sc = json.loads(run_score_path.read_text(encoding="utf-8"))
                except Exception as e:
                    issues.append(f"运行 {rdir.name}/评分.json JSON 损坏: {e}")
                    run_sc = None
                if isinstance(run_sc, dict) and (
                    run_sc.get("official_finalized")
                    or "objective_digest" in run_sc
                    or "scoring_sha256" in run_sc
                    or objective_cache.FORBIDDEN_BLIND_KEYS.intersection(run_sc.keys())
                ):
                    ok_sc, err_sc = objective_cache.verify_objective_record(run_sc, proto=proto)
                    if not ok_sc:
                        issues.append(f"运行 {rdir.name}/评分.json 校验失败: {err_sc}")

            cache_file = objective_cache_dir / f"{rdir.name}.json"
            if cache_file.exists():
                checked_cache_files.add(cache_file.resolve())
                if not is_packed:
                    issues.append(f"运行 {rdir.name} 尚未冻结却已存在官方客观分缓存文件: {cache_file.name}")
                else:
                    try:
                        cobj = json.loads(cache_file.read_text(encoding="utf-8"))
                        cscores = (cobj or {}).get("scores")
                        outer_blind = sorted(objective_cache.FORBIDDEN_BLIND_KEYS.intersection((cobj or {}).keys()))
                        if outer_blind:
                            issues.append(f"官方客观分缓存 {cache_file.name} 外层违规混入盲评字段: {outer_blind}")
                        ok_c, err_c = objective_cache.verify_objective_record(cscores, proto=proto)
                        if not ok_c:
                            issues.append(f"官方客观分缓存 {cache_file.name} 校验失败: {err_c}")
                        elif (
                            cobj.get("scoring_sha256") != cscores.get("scoring_sha256")
                            or cobj.get("deliverable_sha256") != cscores.get("deliverable_sha256")
                            or cobj.get("objective_digest") != cscores.get("objective_digest")
                        ):
                            issues.append(f"官方客观分缓存 {cache_file.name} 外层指纹与内层摘要不一致")
                        elif run_score_path.exists():
                            run_sc2 = json.loads(run_score_path.read_text(encoding="utf-8"))
                            if (
                                isinstance(run_sc2, dict)
                                and run_sc2.get("official_finalized")
                                and run_sc2.get("scoring_sha256") == cscores.get("scoring_sha256")
                                and run_sc2.get("deliverable_sha256") == cscores.get("deliverable_sha256")
                                and run_sc2.get("objective_digest") != cscores.get("objective_digest")
                            ):
                                issues.append(f"运行 {rdir.name}/评分.json 与官方客观分缓存摘要不一致（疑似篡改客观得分）")
                    except Exception as e:
                        issues.append(f"官方客观分缓存 {cache_file.name} 解析失败: {e}")

    # 2b. 全量核查 leaderboard/objective-cache/ 中剩余独立缓存文件（如凭包离线统分生成）
    if objective_cache_dir.exists():
        for cf in sorted(objective_cache_dir.glob("*.json")):
            rcf = cf.resolve()
            if rcf in checked_cache_files:
                continue
            checked_cache_files.add(rcf)
            try:
                cobj = json.loads(cf.read_text(encoding="utf-8"))
                if not isinstance(cobj, dict):
                    issues.append(f"官方客观分缓存 {cf.name} 顶层不是 JSON 对象")
                    continue
                outer_blind = sorted(objective_cache.FORBIDDEN_BLIND_KEYS.intersection(cobj.keys()))
                if outer_blind:
                    issues.append(f"官方客观分缓存 {cf.name} 外层违规混入盲评字段: {outer_blind}")
                cscores = cobj.get("scores")
                ok_c, err_c = objective_cache.verify_objective_record(cscores, proto=None)
                if not ok_c:
                    issues.append(f"官方客观分缓存 {cf.name} 校验失败: {err_c}")
                elif (
                    cobj.get("scoring_sha256") != cscores.get("scoring_sha256")
                    or cobj.get("deliverable_sha256") != cscores.get("deliverable_sha256")
                    or cobj.get("objective_digest") != cscores.get("objective_digest")
                ):
                    issues.append(f"官方客观分缓存 {cf.name} 外层指纹与内层摘要不一致")
            except Exception as e:
                issues.append(f"官方客观分缓存 {cf.name} 解析失败: {e}")

    # 3. 检查匿名盲评包（区分盲评可读区与 sealed/ 封存区，兼容历史 v1 包，严格校验 v2 包）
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

    if blind_dir.exists():
        for pdir in sorted(blind_dir.iterdir()):
            if not pdir.is_dir():
                continue
            has_files = any(f.is_file() for f in pdir.rglob("*"))
            if not has_files:
                continue
            checked_packs += 1
            pid = pdir.name
            bm = map_by_pack.get(pid) or {}
            secret_tokens = set()
            for tok in (bm.get("model"), bm.get("model_id")):
                if tok and len(str(tok).strip()) >= 3:
                    secret_tokens.add(str(tok).strip())
            for cmeta in (bm.get("cases") or {}).values():
                rname = (cmeta or {}).get("run")
                if rname and len(str(rname).strip()) >= 3:
                    secret_tokens.add(str(rname).strip())

            pack_manifest = None
            pack_json_path = pdir / "pack.json"
            if pack_json_path.is_file():
                try:
                    pack_manifest = json.loads(pack_json_path.read_text(encoding="utf-8"))
                except Exception as e:
                    issues.append(f"盲评包 {pid}/pack.json 解析失败: {e}")

            is_v2_pack = bool(
                (isinstance(pack_manifest, dict) and pack_manifest.get("format_version") == "xiaonuo-pack-v2")
                or (pdir / "sealed").exists()
            )

            # 3a. 盲评可读区校验（严格排除 sealed/ 子树）
            for f in pdir.rglob("*"):
                if not f.is_file():
                    continue
                rel = f.relative_to(pdir)
                if rel.parts and rel.parts[0] == "sealed":
                    continue
                if f.name in FORBIDDEN_BLIND_FILES or f.suffix.lower() in FORBIDDEN_BLIND_SUFFIXES:
                    issues.append(f"盲评包 {pid} 盲评可读区混入违禁文件（客观成绩或数据库）: {rel}")
                    continue
                try:
                    content = f.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                for tok in secret_tokens:
                    if re.search(re.escape(tok), content, flags=re.IGNORECASE):
                        issues.append(f"盲评包 {pid}/{rel} 泄露模型或运行身份标识: {tok!r}")
                for score_kw in FORBIDDEN_SCORE_KEYWORDS:
                    if score_kw in content:
                        issues.append(f"盲评包 {pid}/{rel} 疑似混入客观分或计时字段: {score_kw}")

            # 3b. 新 v2 包校验封存区与禁读声明；历史 v1 包向后兼容通过
            if is_v2_pack:
                v2_packs += 1
                readme_path = pdir / "README.md"
                if not readme_path.is_file() or "sealed" not in readme_path.read_text(encoding="utf-8", errors="ignore"):
                    issues.append(f"v2 盲评包 {pid}/README.md 缺失严禁读取 sealed/ 的隔离警示")
                submit_path = pdir / "SUBMIT.md"
                if submit_path.is_file():
                    submit_txt = submit_path.read_text(encoding="utf-8", errors="ignore")
                    if re.search(r"--allow-overwrite|--overwrite-reason|--update", submit_txt):
                        issues.append(f"v2 盲评包 {pid}/SUBMIT.md 违规向普通评委暴露人工纠错覆盖开关")
                _audit_sealed_pack(pdir, pid, pack_manifest, secret_tokens, issues)
            else:
                legacy_v1_packs += 1

    return {
        "ok": len(issues) == 0,
        "checked_runs": checked_runs,
        "checked_packs": checked_packs,
        "v2_packs": v2_packs,
        "legacy_v1_packs": legacy_v1_packs,
        "checked_cache_files": len(checked_cache_files),
        "warnings": warnings,
        "issues": issues,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="执行基准隔离、轮次快照完整性、代码冻结、双区盲评包脱敏与客观缓存防篡改审计")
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
        f"盲评包 {rep['checked_packs']} 个（v2={rep['v2_packs']}, 历史v1={rep['legacy_v1_packs']}），"
        f"客观分缓存 {rep['checked_cache_files']} 份"
    )
    for warn in rep.get("warnings") or []:
        print("  [提示] " + warn)
    if rep["ok"]:
        print("OK：未发现脚本篡改、轮次快照损坏、代码冻结点后改动、草稿残留、客观缓存篡改或盲评身份/客观分泄露。")
        return 0
    for iss in rep["issues"]:
        print("  !! " + iss)
    return 1 if args.strict else 0


if __name__ == "__main__":
    raise SystemExit(main())
