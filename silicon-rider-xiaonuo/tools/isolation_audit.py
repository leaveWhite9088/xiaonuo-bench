#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""隔离与防篡改审计脚本（xiaonuo-bench 统一审计入口）。

用法：
  python tools/isolation_audit.py [--strict] [--json]

核查项：
1. draft/ 临时目录为空或不存在；
2. 种子明文未泄露进仓库，configs/seeds.commit.json 与各局 protocol.json 承诺合法一致；
3. 无选手阶段未打包前预生成的 评分.json；
4. 盲评可读区（leaderboard/blind/<pack_id>/ 顶层）零泄密（无模型名/运行名、无净利/总分/客观分字段、无禁止文件）；
5. v2 双区匿名包 sealed/ 封存区完整性、哈希一致性与脱敏校验（完全向后兼容历史 v1 盲评包）；
6. leaderboard/objective-cache/ 中全部客观分缓存不含 D 层盲评字段且通过双指纹与防伪签名校验。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SCORING_DIR = ROOT / "src" / "scoring"
if str(SCORING_DIR) not in sys.path:
    sys.path.insert(0, str(SCORING_DIR))

import cache_store  # noqa: E402
import objective_cache  # noqa: E402
import sealed_bundle  # noqa: E402
import session_capture  # noqa: E402
from model_identity import canonical_model_id  # noqa: E402

DRAFT_IGNORED_NAMES = {".gitkeep", "README.md"}
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
FORBIDDEN_BLIND_ZONE_FILES = {
    "评分.json",
    "result.json",
    "protocol.json",
    "trace.jsonl",
    "token_usage.json",
    "reviews.jsonl",
    "seeds.json",
}
OBJECTIVE_LEAK_TOKENS = (
    "A_outcome",
    "B_efficiency",
    "C_quality",
    "total_v2_partial",
    "totalProfit",
    "评分.json",
)
CASE_SCORE_LEAK_TOKENS = (
    "总分",
    "净利",
    "最终成绩",
)


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_external_seeds(repo_root: Path) -> tuple[dict[str, int], dict[int, int]]:
    """如外部种子文件存在则加载映射（绝不打印明文种子）。"""
    seeds_file = Path(os.environ.get("SR_SEEDS") or (repo_root.parent / ".sr-seeds" / "seeds.json"))
    if not seeds_file.is_file():
        return {}, {}
    try:
        data = _load_json(seeds_file)
        commit_to_seed: dict[str, int] = {}
        index_to_seed: dict[int, int] = {}
        for item in data.get("seeds") or []:
            seed = int(item["seed"])
            commit = hashlib.sha256(("sr:" + str(seed)).encode("utf-8")).hexdigest()
            commit_to_seed[commit] = seed
            if "index" in item:
                index_to_seed[int(item["index"])] = seed
        return commit_to_seed, index_to_seed
    except Exception:
        return {}, {}


def _find_token_leaks(text: str, tokens: list[str]) -> list[str]:
    hits: list[str] = []
    for tok in tokens:
        if len(tok) < 3:
            continue
        if re.search(re.escape(tok), text, flags=re.IGNORECASE):
            hits.append(tok)
    return hits


def run_audit(
    *,
    repo_root: Path = ROOT,
    runs_dir: Path | None = None,
    blind_dir: Path | None = None,
    blind_maps_dir: Path | None = None,
    objective_cache_dir: Path | None = None,
    draft_dir: Path | None = None,
    seeds_commit_path: Path | None = None,
    require_replay: bool = True,
) -> dict[str, Any]:
    repo_root = Path(repo_root).resolve()
    runs_path = Path(runs_dir).resolve() if runs_dir else (repo_root / "runs")
    blind_path = Path(blind_dir).resolve() if blind_dir else (repo_root / "leaderboard" / "blind")
    maps_path = Path(blind_maps_dir).resolve() if blind_maps_dir else (repo_root / "leaderboard" / "blind-maps")
    cache_path = Path(objective_cache_dir).resolve() if objective_cache_dir else (repo_root / "leaderboard" / "objective-cache")
    draft_path = Path(draft_dir).resolve() if draft_dir else (repo_root / "draft")
    commits_file = Path(seeds_commit_path).resolve() if seeds_commit_path else (repo_root / "configs" / "seeds.commit.json")

    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    stats: dict[str, Any] = {
        "draft_clean": True,
        "runs_checked": 0,
        "packs_checked": 0,
        "packs_v2": 0,
        "packs_v1_legacy": 0,
        "caches_checked": 0,
        "caches_verified": 0,
        "session_captured": 0,
        "session_missing": 0,
    }

    def add_err(code: str, target: str, detail: str) -> None:
        errors.append({"code": code, "target": target, "detail": detail})

    def add_warn(code: str, target: str, detail: str) -> None:
        warnings.append({"code": code, "target": target, "detail": detail})

    # 1) draft/ 清空检查
    if draft_path.exists():
        leftovers = [
            p.relative_to(draft_path).as_posix()
            for p in sorted(draft_path.rglob("*"))
            if p.is_file() and p.name not in DRAFT_IGNORED_NAMES
        ]
        if not leftovers:
            leftovers = [p.name + "/" for p in sorted(draft_path.iterdir()) if p.is_dir()]
        if leftovers:
            stats["draft_clean"] = False
            add_err("draft_not_empty", str(draft_path), f"draft/ 存在未清理文件：{', '.join(leftovers[:10])}")

    # 2) 种子明文禁入仓库 & 承诺核验
    for forbidden_seed in (repo_root / "seeds.json", repo_root / "configs" / "seeds.json"):
        if forbidden_seed.exists():
            add_err("plaintext_seed_in_repo", str(forbidden_seed), "仓库内严禁存放种子明文 seeds.json")

    commit_to_seed, index_to_seed = _load_external_seeds(repo_root)
    registered_commits: set[str] = set()
    if commits_file.is_file():
        try:
            commits_obj = _load_json(commits_file)
            for item in commits_obj.get("commits") or []:
                c_hash = str(item.get("commit") or "").strip().lower()
                if not HEX64_RE.match(c_hash):
                    add_err("invalid_seed_commit_config", str(commits_file), f"非法承诺哈希：{c_hash}")
                    continue
                registered_commits.add(c_hash)
                idx = item.get("index")
                if idx is not None and int(idx) in index_to_seed:
                    expected = hashlib.sha256(("sr:" + str(index_to_seed[int(idx)])).encode("utf-8")).hexdigest()
                    if expected != c_hash:
                        add_err("seed_commit_mismatch", str(commits_file), f"序号 {idx} 的种子与公开承诺不匹配")
        except Exception as e:
            add_err("seed_commit_read_error", str(commits_file), str(e))

    # 读取盲评映射（收集已打包 run 与各包对应敏感词）
    packed_runs: set[str] = set()
    pack_sensitive: dict[str, list[str]] = {}
    pack_case_runs: dict[str, dict[str, str]] = {}
    if maps_path.is_dir():
        for mf in sorted(maps_path.glob("*.blind-map.json")):
            try:
                bm = _load_json(mf)
            except Exception as e:
                add_err("invalid_blind_map", mf.name, f"解析盲评映射失败：{e}")
                continue
            pid = str(bm.get("pack_id") or "").strip()
            toks: set[str] = set()
            for val in (bm.get("model"), bm.get("model_id")):
                if isinstance(val, str) and len(val.strip()) >= 3:
                    toks.add(val.strip())
            case_map: dict[str, str] = {}
            for cid, meta in (bm.get("cases") or {}).items():
                rname = Path(str((meta or {}).get("run") or "")).name
                if rname:
                    packed_runs.add(rname)
                    case_map[cid] = rname
                    if len(rname) >= 3:
                        toks.add(rname)
                    cm = canonical_model_id(rname)
                    if len(cm) >= 3:
                        toks.add(cm)
            if pid:
                pack_sensitive[pid] = sorted(toks, key=len, reverse=True)
                pack_case_runs[pid] = case_map

    # 3) runs/ 核验：种子承诺、无未打包前预生成 评分.json、无明文种子
    finalized_legacy_runs: set[str] = set()
    if runs_path.is_dir():
        for r in sorted(p for p in runs_path.iterdir() if p.is_dir()):
            stats["runs_checked"] += 1
            if (r / "seeds.json").exists():
                add_err("plaintext_seed_in_run", r.name, "运行目录内出现 seeds.json")
            proto_path = r / "protocol.json"
            if proto_path.is_file():
                try:
                    proto = _load_json(proto_path)
                    scene = proto.get("scene") or {}
                    if scene.get("seed_revealed") is True or "seed" in scene or "seed" in proto:
                        add_err("seed_revealed_in_protocol", r.name, "protocol.json 暴露了种子明文或 seed_revealed=true")
                    sc = str(scene.get("seed_commit") or "").strip().lower()
                    if not HEX64_RE.match(sc):
                        add_err("invalid_run_seed_commit", r.name, f"protocol.json 缺少合法 64 位 seed_commit：{sc!r}")
                    elif registered_commits and sc not in registered_commits:
                        add_err("unregistered_seed_commit", r.name, f"seed_commit {sc[:12]}… 不在 configs/seeds.commit.json 预注册表中")
                except Exception as e:
                    add_err("invalid_protocol_json", r.name, str(e))

            legacy_score_path = r / "评分.json"
            if legacy_score_path.is_file():
                if r.name not in packed_runs:
                    add_err(
                        "pre_pack_score_file",
                        f"runs/{r.name}/评分.json",
                        "检测到未打包运行目录已预生成 评分.json（选手阶段严禁运行 score_run.py 或生成客观评分）",
                    )
                else:
                    try:
                        sc_obj = _load_json(legacy_score_path)
                        if not isinstance(sc_obj, dict):
                            add_err("invalid_legacy_score", r.name, "评分.json 不是合法 JSON object")
                        elif any(k in sc_obj and sc_obj[k] is not None for k in objective_cache.FORBIDDEN_BLIND_FIELDS):
                            add_err("legacy_score_contains_blind", r.name, "历史 评分.json 包含禁止的盲评 D 字段")
                        elif sc_obj.get("finalized") is True:
                            finalized_legacy_runs.add(r.name)
                    except Exception as e:
                        add_err("invalid_legacy_score", r.name, str(e))

    # 4 & 5) 盲评包审计：区分盲评可读区（零泄密）与 sealed/ 封存区（v2 完整性与脱敏；兼容历史 v1）
    if blind_path.is_dir():
        for pdir in sorted(p for p in blind_path.iterdir() if p.is_dir()):
            stats["packs_checked"] += 1
            pid = pdir.name
            pack_json_path = pdir / "pack.json"
            if not pack_json_path.is_file():
                add_err("missing_pack_json", pid, "盲评包缺少 pack.json")
                continue
            try:
                pack_obj = _load_json(pack_json_path)
            except Exception as e:
                add_err("invalid_pack_json", pid, str(e))
                continue
            if pack_obj.get("pack_id") != pid:
                add_err("pack_id_mismatch", pid, f"pack.json 中 pack_id={pack_obj.get('pack_id')} 与目录名 {pid} 不一致")

            cases_list = pack_obj.get("cases") or []
            case_ids = [c.get("case_id") for c in cases_list if isinstance(c, dict) and c.get("case_id")]
            if not case_ids:
                add_err("empty_pack_cases", pid, "pack.json 未包含任何有效 case")

            sens_tokens = pack_sensitive.get(pid, [])
            is_v2 = (pack_obj.get("format_version") == "xiaonuo-pack-v2") or (pdir / "sealed").exists()

            # 4a) 审计盲评可读区（顶层文件，排除 sealed/）
            for item in sorted(pdir.iterdir()):
                if item.name == "sealed":
                    continue
                if item.is_dir():
                    add_err("unexpected_blind_subdir", f"{pid}/{item.name}", "盲评可读区出现意外子目录")
                    continue
                if item.name in FORBIDDEN_BLIND_ZONE_FILES or item.name.endswith(".blind-map.json"):
                    add_err("forbidden_blind_file", f"{pid}/{item.name}", "盲评可读区包含禁止文件")
                    continue
                txt = item.read_text(encoding="utf-8", errors="replace")
                leaks = _find_token_leaks(txt, sens_tokens)
                if leaks:
                    add_err("blind_zone_model_leak", f"{pid}/{item.name}", f"盲评可读区泄露模型/运行标识：{', '.join(leaks)}")
                for kw in OBJECTIVE_LEAK_TOKENS:
                    if kw in txt:
                        add_err("blind_zone_objective_leak", f"{pid}/{item.name}", f"盲评可读区泄露客观分字段：{kw}")
                if (item.name.startswith("case-") and item.suffix == ".md") or item.name == "pack.json":
                    for kw in CASE_SCORE_LEAK_TOKENS:
                        if kw in txt:
                            add_err("blind_zone_score_leak", f"{pid}/{item.name}", f"事实卡/清单泄露净利或总分关键词：{kw}")

            if is_v2:
                readme_path = pdir / "README.md"
                if not readme_path.is_file():
                    add_err("missing_readme", pid, "v2 盲评包缺少 README.md")
                else:
                    rm_txt = readme_path.read_text(encoding="utf-8", errors="replace")
                    if "sealed/" not in rm_txt or ("严禁" not in rm_txt and "禁止" not in rm_txt):
                        add_err("readme_missing_sealed_warning", f"{pid}/README.md", "v2 包 README.md 未醒目声明严禁读取 sealed/")

            # 5) 审计 sealed/ 封存区（向后兼容历史 v1 包）
            if not is_v2:
                stats["packs_v1_legacy"] += 1
                add_warn("legacy_v1_pack", pid, "历史 v1 盲评包无 sealed/ 封存区（按规范向后兼容通过）")
                continue

            stats["packs_v2"] += 1
            if pack_obj.get("format_version") != "xiaonuo-pack-v2":
                add_err("invalid_pack_format_version", pid, f"v2 包 pack.json 缺少 format_version=xiaonuo-pack-v2")
            if pack_obj.get("sealed_dir") != "sealed" or pack_obj.get("sealed_manifest") != "sealed/manifest.json":
                add_err("invalid_pack_sealed_refs", pid, "v2 包 pack.json 缺少 sealed_dir/sealed_manifest 字段")

            sealed_dir = pdir / "sealed"
            warn_file = sealed_dir / "DO_NOT_READ_DURING_BLIND_REVIEW.txt"
            if not warn_file.is_file() or not warn_file.read_text(encoding="utf-8", errors="replace").strip():
                add_err("missing_sealed_notice", f"{pid}/sealed", "缺少 DO_NOT_READ_DURING_BLIND_REVIEW.txt")

            s_manifest_path = sealed_dir / "manifest.json"
            if not s_manifest_path.is_file():
                add_err("missing_sealed_manifest", f"{pid}/sealed", "缺少 sealed/manifest.json")
                continue
            try:
                s_manifest = _load_json(s_manifest_path)
            except Exception as e:
                add_err("invalid_sealed_manifest", f"{pid}/sealed/manifest.json", str(e))
                continue

            if s_manifest.get("format_version") != "xiaonuo-pack-v2":
                add_err("sealed_manifest_version", pid, "sealed/manifest.json format_version 不为 xiaonuo-pack-v2")
            if s_manifest.get("blind_judge_forbidden") is not True:
                add_err("sealed_manifest_flag", pid, "sealed/manifest.json 缺少 blind_judge_forbidden=true")
            if s_manifest.get("pack_id") != pid:
                add_err("sealed_manifest_pack_id", pid, "sealed/manifest.json pack_id 与目录不一致")

            s_cases = {c.get("case_id"): c for c in (s_manifest.get("cases") or []) if isinstance(c, dict) and c.get("case_id")}
            for cid in case_ids:
                centry = s_cases.get(cid)
                if not centry:
                    add_err("sealed_missing_case", f"{pid}/{cid}", "sealed/manifest.json 缺少对应 case 条目")
                    continue

                # protocol.json
                p_file = sealed_dir / str(centry.get("protocol_file") or "")
                if not p_file.is_file():
                    add_err("sealed_missing_protocol", f"{pid}/{cid}", f"缺少 {centry.get('protocol_file')}")
                else:
                    p_raw = p_file.read_text(encoding="utf-8", errors="replace")
                    p_leaks = _find_token_leaks(p_raw, sens_tokens)
                    if p_leaks:
                        add_err("sealed_protocol_unredacted", f"{pid}/{cid}/protocol.json", f"封存区 protocol.json 未脱敏：{', '.join(p_leaks)}")
                    try:
                        p_obj = json.loads(p_raw)
                        sc = str(((p_obj.get("scene") or {}).get("seed_commit")) or "").strip().lower()
                        if not HEX64_RE.match(sc):
                            add_err("sealed_protocol_bad_commit", f"{pid}/{cid}", "封存区 protocol.json 缺少合法 seed_commit")
                        if (p_obj.get("scene") or {}).get("seed_revealed") is True or "seed" in p_obj:
                            add_err("sealed_protocol_seed_leak", f"{pid}/{cid}", "封存区 protocol.json 泄露种子明文")
                    except Exception as e:
                        add_err("sealed_protocol_invalid_json", f"{pid}/{cid}", str(e))

                # token_usage.json
                tu_file = sealed_dir / str(centry.get("token_usage_file") or "")
                if not tu_file.is_file():
                    add_err("sealed_missing_token_usage", f"{pid}/{cid}", f"缺少 {centry.get('token_usage_file')}")
                else:
                    tu_raw = tu_file.read_text(encoding="utf-8", errors="replace")
                    tu_leaks = _find_token_leaks(tu_raw, sens_tokens)
                    if tu_leaks:
                        add_err("sealed_token_usage_unredacted", f"{pid}/{cid}/token_usage.json", f"token_usage.json 未脱敏：{', '.join(tu_leaks)}")
                    try:
                        if not isinstance(json.loads(tu_raw), dict):
                            add_err("sealed_token_usage_not_obj", f"{pid}/{cid}", "token_usage.json 必须是 JSON object")
                    except Exception as e:
                        add_err("sealed_token_usage_invalid", f"{pid}/{cid}", str(e))

                # deliverables/（兼容去重压缩归档 bundle.tar.xz 与旧展开文件）
                d_dir = sealed_dir / str(centry.get("deliverables_dir") or "")
                if not d_dir.is_dir():
                    add_err("sealed_missing_deliverables", f"{pid}/{cid}", f"缺少 {centry.get('deliverables_dir')}")
                else:
                    bundle_file = sealed_bundle.bundle_path_in(d_dir)
                    if bundle_file.is_file():
                        b_ok, b_msg, b_manifest = sealed_bundle.verify_bundle(bundle_file)
                        if not b_ok:
                            add_err("sealed_bundle_invalid", f"{pid}/{cid}/{bundle_file.name}", f"封存归档校验失败：{b_msg}")
                        else:
                            b_entries = b_manifest.get("entries") or {}
                            for req_deliv in ("trace.jsonl", "result.json"):
                                if req_deliv not in b_entries:
                                    add_err("sealed_missing_deliverable_file", f"{pid}/{cid}/{req_deliv}", f"封存区归档缺少 {req_deliv}")
                            if "result.json" in b_entries:
                                r_raw = sealed_bundle.read_bundle_text(bundle_file, "result.json")
                                r_leaks = _find_token_leaks(r_raw, sens_tokens)
                                if r_leaks:
                                    add_err("sealed_result_unredacted", f"{pid}/{cid}/result.json", f"封存区 result.json 未脱敏：{', '.join(r_leaks)}")
                    else:
                        for req_deliv in ("trace.jsonl", "result.json"):
                            if not (d_dir / req_deliv).is_file():
                                add_err("sealed_missing_deliverable_file", f"{pid}/{cid}/{req_deliv}", f"封存区交付物缺少 {req_deliv}")
                        if (d_dir / "result.json").is_file():
                            r_raw = (d_dir / "result.json").read_text(encoding="utf-8", errors="replace")
                            r_leaks = _find_token_leaks(r_raw, sens_tokens)
                            if r_leaks:
                                add_err("sealed_result_unredacted", f"{pid}/{cid}/result.json", f"封存区 result.json 未脱敏：{', '.join(r_leaks)}")
                    actual_sha = cache_store.compute_tree_sha256(d_dir)
                    if actual_sha != centry.get("deliverables_sha256"):
                        add_err("sealed_deliverables_sha_mismatch", f"{pid}/{cid}", "封存区 deliverables_sha256 与实际文件内容不符")

                # session/
                sm_file = sealed_dir / str(centry.get("session_meta_file") or "")
                if not sm_file.is_file():
                    add_err("sealed_missing_session_meta", f"{pid}/{cid}", f"缺少 {centry.get('session_meta_file')}")
                else:
                    try:
                        sm_obj = _load_json(sm_file)
                    except Exception as e:
                        add_err("sealed_invalid_session_meta", f"{pid}/{cid}", str(e))
                        continue
                    s_status = sm_obj.get("status")
                    if s_status not in ("captured", "missing"):
                        add_err("sealed_bad_session_status", f"{pid}/{cid}", f"session_meta.status 非法：{s_status!r}")
                    elif s_status != centry.get("session_status"):
                        add_err("sealed_session_status_mismatch", f"{pid}/{cid}", "manifest 与 session_meta 状态不一致")
                    if s_status == "captured":
                        stats["session_captured"] += 1
                        t_name = sm_obj.get("transcript_file")
                        t_file = sm_file.parent / str(t_name or "")
                        if not t_name or not t_file.is_file():
                            add_err("sealed_missing_transcript", f"{pid}/{cid}", "session status=captured 但缺少脱敏会话文件")
                        else:
                            t_bytes = t_file.read_bytes()
                            t_sha = hashlib.sha256(t_bytes).hexdigest()
                            if t_sha != sm_obj.get("redacted_sha256"):
                                add_err("sealed_transcript_sha_mismatch", f"{pid}/{cid}", "脱敏会话文件 SHA-256 与 session_meta 不一致")
                            t_text = t_bytes.decode("utf-8", errors="replace")
                            t_leaks = _find_token_leaks(t_text, sens_tokens)
                            if t_leaks:
                                add_err("sealed_session_unredacted", f"{pid}/{cid}/{t_name}", f"封存区会话日志残留未脱敏标识：{', '.join(t_leaks)}")
                            for pat in session_capture.SECRET_PATTERNS:
                                if pat.search(t_text):
                                    add_err("sealed_session_secret_leak", f"{pid}/{cid}/{t_name}", "封存区会话日志残留疑似密钥/令牌")
                                    break
                    elif s_status == "missing":
                        stats["session_missing"] += 1
                        if not str(sm_obj.get("warning") or "").strip():
                            add_err("sealed_missing_session_no_warning", f"{pid}/{cid}", "session status=missing 时必须写明 warning")

    # 6) leaderboard/objective-cache/ 核验（无 D 层字段 + 双指纹与防伪签名校验）
    # 预先索引 v2 封存区 (run_name -> case_sealed_dir)，兼容凭包离线统分产生的缓存指纹核验
    run_to_sealed_dirs: dict[str, list[Path]] = {}
    if blind_path.is_dir():
        for pid, cmap in pack_case_runs.items():
            sealed_cases_root = blind_path / pid / "sealed" / "cases"
            if not sealed_cases_root.is_dir():
                continue
            for cid, rname in cmap.items():
                cdir = sealed_cases_root / cid
                if (cdir / "protocol.json").is_file() and (cdir / "deliverables" / "result.json").is_file() and (cdir / "deliverables" / "trace.jsonl").is_file():
                    run_to_sealed_dirs.setdefault(rname, []).append(cdir)

    def _compute_sealed_deliv_hash(cdir: Path) -> str:
        named = [
            ("protocol.json", cdir / "protocol.json"),
            ("result.json", cdir / "deliverables" / "result.json"),
            ("trace.jsonl", cdir / "deliverables" / "trace.jsonl"),
        ]
        return objective_cache._hash_named_files(named)

    scoring_hash = objective_cache.compute_scoring_hash(ROOT)
    cached_run_names: set[str] = set()
    if cache_path.is_dir():
        for cf in sorted(cache_path.glob("*.json")):
            stats["caches_checked"] += 1
            run_name = cf.stem
            cached_run_names.add(run_name)
            try:
                obj = _load_json(cf)
            except Exception as e:
                add_err("cache_invalid_json", cf.name, str(e))
                continue
            if not isinstance(obj, dict):
                add_err("cache_not_object", cf.name, "缓存文件必须是 JSON object")
                continue
            if any(k in obj and obj[k] is not None for k in objective_cache.FORBIDDEN_BLIND_FIELDS):
                add_err("cache_contains_blind_fields", cf.name, "客观分缓存包含禁止的盲评 D 字段")
                continue
            if obj.get("scoring_hash") != scoring_hash:
                add_err("cache_scoring_hash_mismatch", cf.name, "客观分缓存 scoring_hash 与当前评分脚本不匹配")
                continue
            commit = obj.get("seed_commit")
            if not isinstance(commit, str) or not HEX64_RE.match(commit):
                add_err("cache_invalid_seed_commit", cf.name, "客观分缓存缺少合法 seed_commit")
                continue

            seed = commit_to_seed.get(commit)
            if seed is not None:
                candidate_delivs: list[str] = []
                local_run = runs_path / run_name
                if local_run.is_dir() and not objective_cache.check_missing_deliverables(local_run):
                    candidate_delivs.append(objective_cache.compute_deliverables_hash(local_run))
                for sdir in run_to_sealed_dirs.get(run_name, []):
                    try:
                        candidate_delivs.append(_compute_sealed_deliv_hash(sdir))
                    except Exception:
                        pass
                if not candidate_delivs and isinstance(obj.get("deliverables_hash"), str):
                    candidate_delivs.append(obj["deliverables_hash"])

                ok = False
                last_reason = "missing_fingerprints"
                for exp_deliv in candidate_delivs:
                    ok, last_reason = objective_cache.verify_objective_cache(
                        obj,
                        seed=seed,
                        expected_commit=commit,
                        scoring_hash=scoring_hash,
                        deliverables_hash=exp_deliv,
                        require_replay=require_replay,
                    )
                    if ok:
                        break
                if not ok:
                    add_err("cache_verify_failed", cf.name, f"客观分缓存签名核验失败：{last_reason}")
                    continue
                stats["caches_verified"] += 1
            else:
                # 若无外部种子明文，仍核验结构字段完整性
                if obj.get("cache_schema_version") != objective_cache.CACHE_SCHEMA_VERSION or not obj.get("attestation"):
                    add_err("cache_missing_attestation", cf.name, "客观分缓存缺少 schema_version 或 attestation")
                    continue
                if require_replay and (obj.get("replay_ok") is not True or obj.get("finalized") is not True):
                    add_err("cache_not_finalized", cf.name, "客观分缓存未标记 replay_ok/finalized")
                    continue
                stats["caches_verified"] += 1
    elif finalized_legacy_runs:
        add_err("missing_objective_cache_dir", str(cache_path), "缺少 leaderboard/objective-cache/ 目录，历史客观分尚未迁移")

    unmigrated = sorted(finalized_legacy_runs - cached_run_names)
    if unmigrated:
        add_err(
            "unmigrated_legacy_caches",
            str(cache_path),
            f"尚有 {len(unmigrated)} 份历史 评分.json 未迁移到 leaderboard/objective-cache/（例：{', '.join(unmigrated[:5])}）",
        )

    return {
        "ok": len(errors) == 0,
        "scoring_hash": scoring_hash,
        "stats": stats,
        "errors": errors,
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="silicon-rider-xiaonuo 隔离与防篡改审计")
    ap.add_argument("--strict", action="store_true", help="发现任何隔离或签名违规时以退出码 1 结束")
    ap.add_argument("--json", dest="as_json", action="store_true", help="输出机器可读 JSON")
    ap.add_argument("--root", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--runs-dir", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--blind-dir", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--blind-maps-dir", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--objective-cache-dir", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--draft-dir", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--seeds-commit", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--no-replay", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)

    report = run_audit(
        repo_root=Path(a.root) if a.root else ROOT,
        runs_dir=Path(a.runs_dir) if a.runs_dir else None,
        blind_dir=Path(a.blind_dir) if a.blind_dir else None,
        blind_maps_dir=Path(a.blind_maps_dir) if a.blind_maps_dir else None,
        objective_cache_dir=Path(a.objective_cache_dir) if a.objective_cache_dir else None,
        draft_dir=Path(a.draft_dir) if a.draft_dir else None,
        seeds_commit_path=Path(a.seeds_commit) if a.seeds_commit else None,
        require_replay=(not a.no_replay),
    )

    if a.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    st = report["stats"]
    print(f"隔离审计汇总（scoring_hash={report['scoring_hash'][:12]}…）：")
    print(f"  - draft/ 清空：{'OK' if st['draft_clean'] else 'FAIL'}")
    print(f"  - runs 检查：{st['runs_checked']} 局")
    print(
        f"  - 盲评包检查：{st['packs_checked']} 个"
        f"（v2 双区包 {st['packs_v2']} 个，历史 v1 兼容包 {st['packs_v1_legacy']} 个；"
        f"会话日志 captured={st['session_captured']} / missing={st['session_missing']}）"
    )
    print(f"  - 客观分缓存（leaderboard/objective-cache/）：检查 {st['caches_checked']} 份，签名核验通过 {st['caches_verified']} 份")
    if report["warnings"]:
        print(f"  - 兼容提示：{len(report['warnings'])} 条（历史 v1 包兼容提示不阻塞 --strict）")
    if report["errors"]:
        print(f"\n发现 {len(report['errors'])} 项隔离/防篡改违规：")
        for err in report["errors"]:
            print(f"  !! [{err['code']}] {err['target']}: {err['detail']}")
        return 1
    print("\nOK：隔离审计全部通过（零泄密、缓存签名完好、无越权预生成评分）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
