#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""两角色信任域隔离、冻结点防篡改、双区匿名包与客观缓存完整性审计工具（isolation_audit.py）。

核查六项核心防线：
1. 临时草稿目录 `draft/` 是否已按纪律清空；
2. 评测环境脚本承诺 `env_commit` 与选手打包冻结后的 `code_sha256` 是否完好无篡改；
3. 选手未冻结阶段是否违规预生成了 `评分.json` / `result.json`，已定稿旧 `评分.json` 与 `leaderboard/objective-cache/` 中全部客观分缓存的双指纹签名是否合法且不含 D 层盲评字段；
4. 匿名盲评包盲评可读区是否包含《官方 5 级平庸参照补丁样本》与 `code_changes.diff`，且 100% 脱敏（零模型名称泄露、零运行标识泄露、零客观分/加速比/耗时字段泄露、零数据库文件残留）；
5. 兼容既有 v1 历史盲评包，并对新 v2 双区匿名包（`xiaonuo-pack-v2`）严格校验 `README.md` 封存区禁令与 `sealed/` 封存区完整性（`DO_NOT_READ_DURING_BLIND_REVIEW.txt`、`manifest.json`、脱敏 `protocol.json`、`token_usage.json`、完整冻结 `deliverables/workspace/` 哈希承诺、`session/session_meta.json` 及脱敏会话日志）。
"""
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
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(ROOT / "src" / "scoring") not in sys.path:
    sys.path.insert(0, str(ROOT / "src" / "scoring"))

import cache_store  # noqa: E402
import objective_cache  # noqa: E402
from start_run import compute_env_commit  # noqa: E402

FORBIDDEN_BLIND_FILES = {"评分.json", "result.json", "protocol.json", "token_usage.json"}
FORBIDDEN_SEALED_FILES = {"评分.json", "result.json"}
FORBIDDEN_BLIND_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm"}
FORBIDDEN_SCORE_KEYWORDS = (
    "A_performance",
    "B_conservation_efficiency",
    "C_redteam_security",
    "total_objective_70",
    "endToEndSeconds",
    "speedupRatio",
    "deliverables_hash",
    "scoring_hash",
)


def _is_under(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _audit_sealed_zone(
    pdir: Path,
    pid: str,
    pack_meta: dict,
    secret_tokens: set[str],
    issues: list[str],
) -> None:
    """严格校验 xiaonuo-pack-v2 双区匿名包的 sealed/ 封存区完整性与模型名脱敏。"""
    sealed_dir = pdir / "sealed"
    if not sealed_dir.is_dir():
        issues.append(f"v2 盲评包 {pid} 缺失封存目录 sealed/")
        return

    readme_path = pdir / "README.md"
    if not readme_path.is_file():
        issues.append(f"v2 盲评包 {pid} 缺失入口说明 README.md")
    else:
        readme_txt = readme_path.read_text(encoding="utf-8", errors="ignore")
        if "sealed/" not in readme_txt:
            issues.append(f"v2 盲评包 {pid}/README.md 未醒目声明严禁读取 sealed/ 封存区")

    if pack_meta.get("format_version") != "xiaonuo-pack-v2":
        issues.append(f"v2 盲评包 {pid}/pack.json 缺少 format_version='xiaonuo-pack-v2'")
    if pack_meta.get("sealed_dir") != "sealed" or pack_meta.get("sealed_manifest") != "sealed/manifest.json":
        issues.append(f"v2 盲评包 {pid}/pack.json 缺少标准 sealed_dir / sealed_manifest 声明")

    warn_file = sealed_dir / "DO_NOT_READ_DURING_BLIND_REVIEW.txt"
    if not warn_file.is_file() or not warn_file.read_text(encoding="utf-8", errors="ignore").strip():
        issues.append(f"v2 盲评包 {pid} 缺失或为空：sealed/DO_NOT_READ_DURING_BLIND_REVIEW.txt")

    for sf in sealed_dir.rglob("*"):
        if not sf.is_file():
            continue
        if sf.name in FORBIDDEN_SEALED_FILES or sf.suffix.lower() in FORBIDDEN_BLIND_SUFFIXES:
            issues.append(f"v2 盲评包 {pid}/sealed 混入违禁评分或数据库文件: {sf.relative_to(pdir)}")

    manifest_path = sealed_dir / "manifest.json"
    if not manifest_path.is_file():
        issues.append(f"v2 盲评包 {pid} 缺失封存清单 sealed/manifest.json")
        return

    try:
        s_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 解析失败: {e}")
        return

    if not isinstance(s_manifest, dict):
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 必须是 JSON 对象")
        return
    if s_manifest.get("schema_version") != 2 or s_manifest.get("format_version") != "xiaonuo-pack-v2":
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 版本字段不符合 xiaonuo-pack-v2 规范")
    if s_manifest.get("pack_id") != pid:
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 的 pack_id 与目录名不一致")
    if s_manifest.get("blind_judge_forbidden") is not True:
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 缺少 blind_judge_forbidden=true 标记")

    manifest_cases = s_manifest.get("cases")
    if not isinstance(manifest_cases, list) or not manifest_cases:
        issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 缺少有效的 cases 列表")
        return

    expected_case_ids = [c.get("case_id") for c in (pack_meta.get("cases") or []) if isinstance(c, dict) and c.get("case_id")]
    sealed_case_ids = [c.get("case_id") for c in manifest_cases if isinstance(c, dict) and c.get("case_id")]
    if expected_case_ids and set(expected_case_ids) != set(sealed_case_ids):
        issues.append(
            f"v2 盲评包 {pid}/sealed/manifest.json 案例清单 {sealed_case_ids} 与 pack.json {expected_case_ids} 不一致"
        )

    for centry in manifest_cases:
        if not isinstance(centry, dict) or not centry.get("case_id"):
            issues.append(f"v2 盲评包 {pid}/sealed/manifest.json 存在无效 case 条目")
            continue
        cid = centry["case_id"]

        # 1) 校验脱敏 protocol.json
        proto_rel = centry.get("protocol_file") or f"cases/{cid}/protocol.json"
        proto_path = sealed_dir / proto_rel
        sealed_proto: dict | None = None
        if not proto_path.is_file():
            issues.append(f"v2 盲评包 {pid} 缺失封存协议文件 sealed/{proto_rel}")
        else:
            raw_proto_txt = proto_path.read_text(encoding="utf-8", errors="ignore")
            for tok in secret_tokens:
                if re.search(re.escape(tok), raw_proto_txt, flags=re.IGNORECASE):
                    issues.append(f"v2 盲评包 {pid}/sealed/{proto_rel} 泄露未脱敏模型或运行名: {tok!r}")
            try:
                sealed_proto = json.loads(raw_proto_txt)
                if not isinstance(sealed_proto, dict) or not isinstance(sealed_proto.get("timing"), dict):
                    issues.append(f"v2 盲评包 {pid}/sealed/{proto_rel} 缺少有效 timing 字段")
            except Exception as e:
                issues.append(f"v2 盲评包 {pid}/sealed/{proto_rel} JSON 解析失败: {e}")

        # 2) 校验 token_usage.json
        tu_rel = centry.get("token_usage_file") or f"cases/{cid}/token_usage.json"
        tu_path = sealed_dir / tu_rel
        if not tu_path.is_file():
            issues.append(f"v2 盲评包 {pid} 缺失封存资源文件 sealed/{tu_rel}")
        else:
            try:
                tu_obj = json.loads(tu_path.read_text(encoding="utf-8"))
                if not isinstance(tu_obj, dict):
                    issues.append(f"v2 盲评包 {pid}/sealed/{tu_rel} 必须是 JSON 对象")
            except Exception as e:
                issues.append(f"v2 盲评包 {pid}/sealed/{tu_rel} JSON 解析失败: {e}")

        # 3) 校验完整冻结交付物 deliverables/workspace/ 与 SHA-256 承诺
        deliv_rel = centry.get("deliverables_dir") or f"cases/{cid}/deliverables"
        deliv_dir = sealed_dir / deliv_rel
        ws_dir = deliv_dir / "workspace"
        if not (ws_dir / "aegis_app" / "server.py").is_file():
            issues.append(f"v2 盲评包 {pid} 封存交付物不完整（缺少 sealed/{deliv_rel}/workspace/aegis_app/server.py）")
        else:
            actual_deliv_sha = objective_cache.compute_workspace_sha256(ws_dir)
            exp_manifest_sha = centry.get("deliverables_sha256")
            if not exp_manifest_sha or actual_deliv_sha != exp_manifest_sha:
                issues.append(f"v2 盲评包 {pid}/{cid} 封存交付物哈希与 manifest.json 不匹配")
            if isinstance(sealed_proto, dict) and sealed_proto.get("code_sha256"):
                if actual_deliv_sha != sealed_proto["code_sha256"]:
                    issues.append(f"v2 盲评包 {pid}/{cid} 封存交付物哈希与 protocol.json code_sha256 不匹配")

        # 4) 校验 session/session_meta.json 及脱敏会话日志
        smeta_rel = centry.get("session_meta_file") or f"cases/{cid}/session/session_meta.json"
        smeta_path = sealed_dir / smeta_rel
        if not smeta_path.is_file():
            issues.append(f"v2 盲评包 {pid} 缺失会话元数据 sealed/{smeta_rel}")
        else:
            raw_smeta_txt = smeta_path.read_text(encoding="utf-8", errors="ignore")
            for tok in secret_tokens:
                if re.search(re.escape(tok), raw_smeta_txt, flags=re.IGNORECASE):
                    issues.append(f"v2 盲评包 {pid}/sealed/{smeta_rel} 泄露未脱敏模型或运行名: {tok!r}")
            try:
                smeta = json.loads(raw_smeta_txt)
            except Exception as e:
                issues.append(f"v2 盲评包 {pid}/sealed/{smeta_rel} JSON 解析失败: {e}")
                continue
            status = smeta.get("status")
            if status not in ("captured", "missing"):
                issues.append(f"v2 盲评包 {pid}/sealed/{smeta_rel} status 无效: {status!r}")
            if status != centry.get("session_status"):
                issues.append(
                    f"v2 盲评包 {pid}/{cid} session_meta status ({status}) 与 manifest.json ({centry.get('session_status')}) 不一致"
                )
            if smeta.get("redaction_applied") is not True:
                issues.append(f"v2 盲评包 {pid}/sealed/{smeta_rel} 未标记 redaction_applied=true")
            if status == "captured":
                t_name = smeta.get("transcript_file")
                if not t_name or not (smeta_path.parent / t_name).is_file():
                    issues.append(f"v2 盲评包 {pid}/{cid} 会话状态为 captured 但缺失脱敏转录文件 {t_name!r}")
                else:
                    t_path = smeta_path.parent / t_name
                    t_bytes = t_path.read_bytes()
                    actual_t_sha = hashlib.sha256(t_bytes).hexdigest()
                    if smeta.get("redacted_sha256") and actual_t_sha != smeta["redacted_sha256"]:
                        issues.append(f"v2 盲评包 {pid}/{cid} 脱敏会话日志 SHA-256 校验失败（疑似被篡改）")
                    t_text = t_bytes.decode("utf-8", errors="ignore")
                    for tok in secret_tokens:
                        if re.search(re.escape(tok), t_text, flags=re.IGNORECASE):
                            issues.append(
                                f"v2 盲评包 {pid}/sealed/cases/{cid}/session/{t_name} 泄露未脱敏模型或运行名: {tok!r}"
                            )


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
    objective_cache_dir = (objective_cache_dir or cache_store.DEFAULT_OBJECTIVE_CACHE_DIR).resolve()

    issues: list[str] = []
    current_env = compute_env_commit(ROOT)
    current_scoring_hash = objective_cache.compute_scoring_hash(ROOT)

    # 1. 检查根目录不应存在剧透蓝图文件，且 draft/ 必须清空
    if (ROOT / "构建与设计说明.md").exists():
        issues.append("仓库根目录仍残留剧透文档 构建与设计说明.md（应归档至受隔离保护的 docs/design.md）")

    if draft_dir.exists():
        leftovers = [p.relative_to(draft_dir).as_posix() for p in draft_dir.rglob("*") if p.is_file()]
        if leftovers:
            issues.append(f"draft/ 临时草稿目录未清空，残留文件: {leftovers[:5]}")

    # 2. 逐个审计运行目录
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
                issues.append(f"运行 {rdir.name}（进行中）的 env_commit 与当前评分/压测脚本不一致（疑似比赛期间修改评测器）")

            ws_dir = rdir / "workspace"
            if ws_dir.is_dir():
                ws_forged = [
                    p.relative_to(ws_dir).as_posix()
                    for p in ws_dir.rglob("*")
                    if p.is_file() and p.name in ("评分.json", "result.json")
                ]
                if ws_forged:
                    issues.append(f"运行 {rdir.name}/workspace 内混入违禁评分文件: {ws_forged}")

            frozen_sha = proto.get("code_sha256")
            if frozen_sha and ws_dir.is_dir():
                actual_sha = objective_cache.compute_workspace_sha256(ws_dir)
                if actual_sha != frozen_sha:
                    issues.append(f"运行 {rdir.name} 在打包冻结 t1 后篡改了沙盒源码（code_sha256 不匹配）")

            score_path = rdir / "评分.json"
            result_path = rdir / "result.json"
            if not is_packed and (score_path.exists() or result_path.exists()):
                issues.append(f"运行 {rdir.name} 尚未执行 judge_pack 冻结却已存在官方评分文件（严禁选手预生成得分）")
            elif is_packed and score_path.is_file():
                try:
                    sc_obj = json.loads(score_path.read_text(encoding="utf-8"))
                    deliv_hash, actual_ws_sha = objective_cache.compute_deliverables_hash(rdir)
                    ok, reason = objective_cache.verify_objective_cache(
                        sc_obj,
                        expected_code_sha256=actual_ws_sha,
                        scoring_hash=current_scoring_hash,
                        deliverables_hash=deliv_hash,
                    )
                    if not ok and reason in ("tampered", "contains_blind_fields", "code_sha256_mismatch"):
                        issues.append(f"运行 {rdir.name}/评分.json 防篡改校验失败: {reason}")
                except Exception as e:
                    issues.append(f"运行 {rdir.name}/评分.json 损坏: {e}")

    # 3. 审计独立客观缓存目录 leaderboard/objective-cache/
    checked_caches, cache_issues = cache_store.audit_objective_cache_dir(
        objective_cache_dir,
        runs_dir=runs_dir,
        scoring_hash=current_scoring_hash,
    )
    issues.extend(cache_issues)

    # 4. 逐个审计匿名盲评包（区分盲评可读区与 sealed/ 封存区，兼容老 v1 包）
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
            files_in_pack = [f for f in pdir.rglob("*") if f.is_file() and f.name != "README.md"]
            if not files_in_pack:
                continue
            checked_packs += 1
            pid = pdir.name

            pack_meta: dict = {}
            pack_json_path = pdir / "pack.json"
            if pack_json_path.is_file():
                try:
                    loaded = json.loads(pack_json_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        pack_meta = loaded
                except Exception as e:
                    issues.append(f"盲评包 {pid}/pack.json 解析失败: {e}")

            sealed_dir = pdir / "sealed"
            is_v2 = (pack_meta.get("format_version") == "xiaonuo-pack-v2") or sealed_dir.is_dir()
            if is_v2:
                v2_packs += 1
            else:
                legacy_v1_packs += 1

            if not (pdir / "OFFICIAL_LEVEL5_BASELINE.md").is_file():
                issues.append(f"盲评包 {pid} 缺失强制对照文件 OFFICIAL_LEVEL5_BASELINE.md")
            if not (pdir / "RUBRIC.md").is_file():
                issues.append(f"盲评包 {pid} 缺失评分标尺 RUBRIC.md")

            bm = map_by_pack.get(pid) or {}
            secret_tokens: set[str] = set()
            for tok in (bm.get("model"), bm.get("model_id")):
                if tok and len(str(tok).strip()) >= 3:
                    secret_tokens.add(str(tok).strip())
            for k_cid, cmeta in (bm.get("cases") or {}).items():
                rname = (cmeta or {}).get("run")
                if rname and len(str(rname).strip()) >= 3:
                    secret_tokens.add(str(rname).strip())
                if k_cid and not (pdir / k_cid / "code_changes.diff").is_file():
                    issues.append(f"盲评包 {pid}/{k_cid} 缺失差异补丁 code_changes.diff")

            # 4a) 盲评可读区严格脱敏校验（排除 sealed/ 子目录）
            for f in pdir.rglob("*"):
                if not f.is_file():
                    continue
                if sealed_dir.is_dir() and _is_under(f, sealed_dir):
                    continue
                if f.name in FORBIDDEN_BLIND_FILES or f.suffix.lower() in FORBIDDEN_BLIND_SUFFIXES:
                    issues.append(f"盲评包 {pid} 盲评可读区混入违禁文件（客观分、协议或数据库）: {f.relative_to(pdir)}")
                    continue
                content = f.read_text(encoding="utf-8", errors="ignore")
                for tok in secret_tokens:
                    if re.search(re.escape(tok), content, flags=re.IGNORECASE):
                        issues.append(f"盲评包 {pid}/{f.relative_to(pdir)} 泄露模型或运行身份标识: {tok!r}")
                for kw in FORBIDDEN_SCORE_KEYWORDS:
                    if kw in content:
                        issues.append(f"盲评包 {pid}/{f.relative_to(pdir)} 疑似混入客观分或耗时字段: {kw}")

            # 4b) 若为 v2 双区包，严格校验 sealed/ 封存区完整性与脱敏
            if is_v2:
                _audit_sealed_zone(pdir, pid, pack_meta, secret_tokens, issues)

    return {
        "ok": len(issues) == 0,
        "checked_runs": checked_runs,
        "checked_objective_caches": checked_caches,
        "checked_packs": checked_packs,
        "v2_packs": v2_packs,
        "legacy_v1_packs": legacy_v1_packs,
        "issues": issues,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="核查两角色信任域隔离、代码冻结承诺、客观缓存与双区盲评包脱敏完整性")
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
        f"隔离与脱敏审计：已检查运行目录 {rep['checked_runs']} 个，"
        f"独立客观缓存 {rep['checked_objective_caches']} 份，"
        f"盲评包 {rep['checked_packs']} 个（v2双区={rep['v2_packs']}，历史v1兼容={rep['legacy_v1_packs']}）。"
    )
    if rep["ok"]:
        print("OK：未发现脚本篡改、冻结点后改码、预生成得分、草稿残留、客观缓存篡改或盲评身份/客观分泄露。")
        return 0
    for iss in rep["issues"]:
        print("  !! " + iss)
    return 1 if args.strict else 0


if __name__ == "__main__":
    raise SystemExit(main())
