#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨库统一盲评隔离与防篡改审计工具：python tools/isolation_audit.py --strict

审计范围：
1. 草稿目录清空校验（draft/ 与 runs/*/draft/ 不得残留非 .gitkeep 文件）；
2. 拦截未打包前预生成 runs/*/评分.json（选手阶段严禁提前计算客观分）；
3. 盲评包双区隔离审计（leaderboard/blind/<pack_id>/）：
   - 新 v2 包（xiaonuo-pack-v2）：
     * 盲评可读区：必须含 README.md / RUBRIC.md / SUBMIT.md / pack.json，README 须醒目禁止读 sealed/，
       不得暴露维护侧覆写参数或旧 --list-missing，不得含模型真名、run_id、客观得分/探针通过数或禁止文件；
     * sealed/ 封存区：必须含 DO_NOT_READ_DURING_BLIND_REVIEW.txt、manifest.json，各 case 须含
       protocol.json（零未脱敏模型真名）、token_usage.json、deliverables/（含 delivery/ 且哈希一致）、
       session/session_meta.json（及捕获态 transcript_redacted 哈希一致且零模型真名泄露）；
   - 历史 v1 盲评包（无 sealed/）：向后兼容放行（不因无 sealed/ 报错），但仍严格核查零模型名泄露与无禁止文件；
4. 独立客观分缓存审计（leaderboard/objective-cache/*.json）：
   - 严禁包含任何 D 层盲评或总分字段；
   - 双指纹（评分脚本指纹 + delivery_sha256 + payload_sha256）全部防篡改校验通过。
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCORING_DIR = ROOT / "src" / "scoring"
if str(SCORING_DIR) not in sys.path:
    sys.path.insert(0, str(SCORING_DIR))

import objective_cache  # noqa: E402
import sealed_bundle  # noqa: E402

V2_BLIND_FORBIDDEN_FILES = frozenset(
    {
        "评分.json",
        "事实卡数据.json",
        "protocol.json",
        "token_usage.json",
        "reviews.jsonl",
    }
)

V2_BLIND_FORBIDDEN_KEYWORDS = (
    "客观覆盖率硬锚点表",
    "A1 独立根因暗病全闭环",
    "A2 全库跨表脏账与子账本平账",
    "objective_score",
    "elapsed_minutes",
    "T_score",
)

V2_DOC_FORBIDDEN_FLAGS = (
    "--allow-overwrite",
    "--overwrite-reason",
    "--correction-reason",
    "--list-missing",
)


def _hash_directory_tree(root_dir: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root_dir).as_posix()
        file_sha = hashlib.sha256(p.read_bytes()).hexdigest()
        h.update(f"{rel}:{file_sha}\n".encode("utf-8"))
    return h.hexdigest()


def _is_protocol_frozen(proto: dict[str, Any]) -> bool:
    status = str(proto.get("status") or "").strip().lower()
    if status == "running":
        return False
    if status in {"frozen", "finished", "completed", "packed"}:
        return True
    timing = proto.get("timing") or {}
    return timing.get("t1_epoch") is not None


def _collect_sensitive_tokens(bm: dict[str, Any] | None) -> list[str]:
    if not bm:
        return []
    toks: set[str] = set()
    for item in bm.get("mappings") or []:
        for k in ("model", "model_id", "run_id"):
            val = str(item.get(k) or "").strip()
            if len(val) >= 3:
                toks.add(val)
    return sorted(toks, key=len, reverse=True)


def _scan_text_for_tokens(text: str, tokens: list[str]) -> list[str]:
    hits: list[str] = []
    for tok in tokens:
        if re.search(re.escape(tok), text, flags=re.IGNORECASE):
            hits.append(tok)
    return hits


def run_isolation_audit(
    repo_root: Path = ROOT,
    *,
    cache_dir: Path | None = None,
    pack_dir_only: Path | None = None,
) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    runs_dir = root / "runs"
    blind_dir = root / "leaderboard" / "blind"
    blind_maps_dir = root / "leaderboard" / "blind-maps"
    obj_cache_dir = Path(cache_dir).resolve() if cache_dir else (root / "leaderboard" / "objective-cache")

    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    summary: dict[str, int] = {
        "v2_packs_checked": 0,
        "legacy_v1_packs_checked": 0,
        "cache_files_checked": 0,
        "runs_checked": 0,
    }

    def add_err(code: str, path: str, msg: str) -> None:
        errors.append({"code": code, "path": path, "message": msg})

    def add_warn(code: str, path: str, msg: str) -> None:
        warnings.append({"code": code, "path": path, "message": msg})

    # 加载全部 blind-maps
    maps_by_pack: dict[str, dict[str, Any]] = {}
    packed_run_ids: set[str] = set()
    if blind_maps_dir.is_dir():
        for mf in sorted(blind_maps_dir.glob("*.blind-map.json")):
            try:
                bm = json.loads(mf.read_text(encoding="utf-8"))
                pid = str(bm.get("pack_id") or "").strip()
                if pid:
                    maps_by_pack[pid] = bm
                for item in bm.get("mappings") or []:
                    rid = str(item.get("run_id") or "").strip()
                    if rid:
                        packed_run_ids.add(rid)
            except Exception as exc:
                add_err("BLIND_MAP_INVALID", str(mf), f"私有映射 JSON 解析失败: {exc}")

    # 1. 审计 draft/ 目录清空
    if pack_dir_only is None:
        draft_dirs = [root / "draft"]
        if runs_dir.is_dir():
            for rd in sorted(runs_dir.iterdir()):
                if rd.is_dir() and (rd / "draft").is_dir():
                    draft_dirs.append(rd / "draft")
        for dd in draft_dirs:
            if not dd.is_dir():
                continue
            leftovers = [p.name for p in sorted(dd.iterdir()) if p.name != ".gitkeep"]
            if leftovers:
                add_err("DRAFT_NOT_EMPTY", str(dd), f"draft 目录未清空，残留：{', '.join(leftovers[:5])}")

    # 2. 拦截未打包前预生成 runs/*/评分.json
    if pack_dir_only is None and runs_dir.is_dir():
        for rd in sorted(runs_dir.iterdir()):
            if not rd.is_dir():
                continue
            summary["runs_checked"] += 1
            score_f = rd / "评分.json"
            if score_f.is_file():
                proto_f = rd / "protocol.json"
                run_id = rd.name
                frozen = True
                if proto_f.is_file():
                    try:
                        proto = json.loads(proto_f.read_text(encoding="utf-8"))
                        run_id = str(proto.get("run_id") or rd.name).strip()
                        frozen = _is_protocol_frozen(proto)
                    except Exception:
                        pass
                if (not frozen) or (run_id not in packed_run_ids):
                    add_err(
                        "PREMATURE_SCORE_JSON",
                        str(score_f),
                        f"运行局 {run_id} 尚未完成冻结与盲评打包即出现 评分.json（违反盲评隔离原则）",
                    )

    # 3. 审计盲评包（区分新 v2 双区包与历史 v1 兼容包）
    pack_targets: list[Path] = []
    if pack_dir_only is not None:
        pack_targets = [Path(pack_dir_only).resolve()]
    elif blind_dir.is_dir():
        pack_targets = [p for p in sorted(blind_dir.iterdir()) if p.is_dir()]

    for pdir in pack_targets:
        pack_json_path = pdir / "pack.json"
        if not pack_json_path.is_file():
            add_err("PACK_MANIFEST_MISSING", str(pdir), "盲评包缺少 pack.json")
            continue
        try:
            pmeta = json.loads(pack_json_path.read_text(encoding="utf-8"))
        except Exception as exc:
            add_err("PACK_MANIFEST_INVALID", str(pack_json_path), f"pack.json 解析失败: {exc}")
            continue

        pack_id = str(pmeta.get("pack_id") or pdir.name).strip()
        bm = maps_by_pack.get(pack_id)
        sens_tokens = _collect_sensitive_tokens(bm)
        is_v2 = (pmeta.get("format_version") == "xiaonuo-pack-v2") or (pdir / "sealed").exists()

        if not is_v2:
            # 历史 v1 盲评包：向后兼容，仅检查零身份泄露与禁止文件
            summary["legacy_v1_packs_checked"] += 1
            for f in sorted(pdir.rglob("*")):
                if not f.is_file():
                    continue
                if f.name in {"评分.json"} or f.name.endswith(".blind-map.json"):
                    add_err("V1_FORBIDDEN_FILE", str(f), f"历史盲评包内出现禁止文件: {f.name}")
                txt = f.read_text(encoding="utf-8", errors="ignore")
                leaked = _scan_text_for_tokens(txt, sens_tokens)
                if leaked:
                    add_err("V1_IDENTITY_LEAK", str(f), f"历史盲评包泄露模型/运行名: {', '.join(leaked)}")
            continue

        # 新 v2 双区匿名包严格审计
        summary["v2_packs_checked"] += 1
        for req_doc in ("README.md", "RUBRIC.md", "SUBMIT.md", "pack.json"):
            if not (pdir / req_doc).is_file():
                add_err("V2_MISSING_DOC", str(pdir / req_doc), f"v2 盲评包缺少必备文件 {req_doc}")

        if (pdir / "README.md").is_file():
            readme_txt = (pdir / "README.md").read_text(encoding="utf-8", errors="ignore")
            if "sealed/" not in readme_txt:
                add_err("V2_README_NO_SEALED_WARNING", str(pdir / "README.md"), "README.md 未醒目声明严禁读取 sealed/")

        # 3a. 盲评可读区（排除 sealed/）
        sealed_root = (pdir / "sealed").resolve()
        for f in sorted(pdir.rglob("*")):
            if not f.is_file():
                continue
            if f.resolve().is_relative_to(sealed_root):
                continue
            rel = f.relative_to(pdir).as_posix()
            if f.name in V2_BLIND_FORBIDDEN_FILES or f.name.endswith(".blind-map.json"):
                add_err("V2_BLIND_FORBIDDEN_FILE", str(f), f"盲评可读区出现禁止文件: {rel}")
                continue
            txt = f.read_text(encoding="utf-8", errors="ignore")
            leaked = _scan_text_for_tokens(txt, sens_tokens)
            if leaked:
                add_err("V2_BLIND_IDENTITY_LEAK", str(f), f"盲评可读区泄露模型/运行名: {', '.join(leaked)}")
            if f.name in {"README.md", "JUDGE_README.md", "SUBMIT.md", "RUBRIC.md"}:
                for bad_flag in V2_DOC_FORBIDDEN_FLAGS:
                    if bad_flag in txt:
                        add_err("V2_DOC_FORBIDDEN_FLAG", str(f), f"盲评文档暴露禁止参数 {bad_flag}")
            if f.name.startswith("case-") and f.name.endswith(".md"):
                for kw in V2_BLIND_FORBIDDEN_KEYWORDS:
                    if kw in txt:
                        add_err("V2_OBJECTIVE_LEAK", str(f), f"盲评可读区泄露客观探针/得分关键词: {kw}")

        # 3b. sealed/ 封存区完整性与脱敏审计
        warn_file = sealed_root / "DO_NOT_READ_DURING_BLIND_REVIEW.txt"
        smanifest_file = sealed_root / "manifest.json"
        if not warn_file.is_file():
            add_err("V2_SEALED_WARNING_MISSING", str(warn_file), "sealed/ 缺少 DO_NOT_READ_DURING_BLIND_REVIEW.txt")
        if not smanifest_file.is_file():
            add_err("V2_SEALED_MANIFEST_MISSING", str(smanifest_file), "sealed/ 缺少 manifest.json")
            continue

        try:
            smanifest = json.loads(smanifest_file.read_text(encoding="utf-8"))
        except Exception as exc:
            add_err("V2_SEALED_MANIFEST_INVALID", str(smanifest_file), f"sealed/manifest.json 解析失败: {exc}")
            continue

        if smanifest.get("schema_version") != 2 or smanifest.get("format_version") != "xiaonuo-pack-v2":
            add_err("V2_SEALED_SCHEMA_MISMATCH", str(smanifest_file), "sealed/manifest.json 版本字段不符合 xiaonuo-pack-v2")
        if smanifest.get("blind_judge_forbidden") is not True:
            add_err("V2_SEALED_FLAG_INVALID", str(smanifest_file), "sealed/manifest.json 缺少 blind_judge_forbidden=true")

        pack_case_ids = [str(c["case_id"]) for c in pmeta.get("cases") or []]
        sealed_cases = smanifest.get("cases") or []
        sealed_case_ids = [str(c.get("case_id")) for c in sealed_cases]
        if pack_case_ids != sealed_case_ids:
            add_err(
                "V2_SEALED_CASES_MISMATCH",
                str(smanifest_file),
                f"sealed cases {sealed_case_ids} 与 pack.json {pack_case_ids} 不一致",
            )

        for sc in sealed_cases:
            cid = str(sc.get("case_id") or "")
            proto_rel = str(sc.get("protocol_file") or f"cases/{cid}/protocol.json")
            tu_rel = str(sc.get("token_usage_file") or f"cases/{cid}/token_usage.json")
            deliv_rel = str(sc.get("deliverables_dir") or f"cases/{cid}/deliverables")
            smeta_rel = str(sc.get("session_meta_file") or f"cases/{cid}/session/session_meta.json")

            proto_f = sealed_root / proto_rel
            tu_f = sealed_root / tu_rel
            deliv_d = sealed_root / deliv_rel
            smeta_f = sealed_root / smeta_rel

            # protocol.json 存在且脱敏
            if not proto_f.is_file():
                add_err("V2_SEALED_PROTOCOL_MISSING", str(proto_f), f"{cid} 缺少 sealed protocol.json")
            else:
                ptxt = proto_f.read_text(encoding="utf-8", errors="ignore")
                try:
                    json.loads(ptxt)
                except Exception as exc:
                    add_err("V2_SEALED_PROTOCOL_INVALID", str(proto_f), f"protocol.json 解析失败: {exc}")
                leaked = _scan_text_for_tokens(ptxt, sens_tokens)
                if leaked:
                    add_err("V2_SEALED_PROTOCOL_LEAK", str(proto_f), f"sealed protocol.json 含未脱敏模型/运行名: {', '.join(leaked)}")

            # token_usage.json 存在且合法
            if not tu_f.is_file():
                add_err("V2_SEALED_TOKEN_USAGE_MISSING", str(tu_f), f"{cid} 缺少 sealed token_usage.json")
            else:
                try:
                    tu_obj = json.loads(tu_f.read_text(encoding="utf-8"))
                    if not isinstance(tu_obj, dict):
                        add_err("V2_SEALED_TOKEN_USAGE_INVALID", str(tu_f), "token_usage.json 必须为 JSON 对象")
                except Exception as exc:
                    add_err("V2_SEALED_TOKEN_USAGE_INVALID", str(tu_f), f"token_usage.json 解析失败: {exc}")

            # deliverables/ 完整性与哈希校验（兼容去重压缩归档 bundle.tar.xz 与旧展开目录）
            bundle_f = sealed_bundle.bundle_path_in(deliv_d)
            deliv_ok = False
            if bundle_f.is_file():
                b_ok, b_msg, b_manifest = sealed_bundle.verify_bundle(bundle_f)
                if not b_ok:
                    add_err("V2_SEALED_BUNDLE_INVALID", str(bundle_f), f"{cid} 封存归档校验失败: {b_msg}")
                elif not any(k.startswith("delivery/") for k in (b_manifest.get("entries") or {})):
                    add_err("V2_SEALED_DELIVERY_MISSING", str(bundle_f), f"{cid} 封存归档缺少 delivery/ 内容")
                else:
                    deliv_ok = True
            elif (deliv_d / "delivery").is_dir():
                deliv_ok = True
            else:
                add_err("V2_SEALED_DELIVERY_MISSING", str(deliv_d), f"{cid} deliverables 缺少 delivery/ 目录或 bundle.tar.xz")

            if deliv_ok:
                exp_dsha = str(sc.get("deliverables_sha256") or "").strip()
                if not exp_dsha:
                    add_err("V2_SEALED_DELIV_SHA_MISSING", str(smanifest_file), f"{cid} 缺少 deliverables_sha256")
                else:
                    actual_dsha = _hash_directory_tree(deliv_d)
                    if actual_dsha != exp_dsha:
                        add_err(
                            "V2_SEALED_DELIV_TAMPERED",
                            str(deliv_d),
                            f"{cid} deliverables_sha256 校验失败: expected={exp_dsha[:12]} actual={actual_dsha[:12]}",
                        )

            # session/ 校验与脱敏核验
            if not smeta_f.is_file():
                add_err("V2_SEALED_SESSION_META_MISSING", str(smeta_f), f"{cid} 缺少 session_meta.json")
            else:
                sm_txt = smeta_f.read_text(encoding="utf-8", errors="ignore")
                leaked_sm = _scan_text_for_tokens(sm_txt, sens_tokens)
                if leaked_sm:
                    add_err("V2_SEALED_SESSION_LEAK", str(smeta_f), f"session_meta.json 泄露模型/运行名: {', '.join(leaked_sm)}")
                try:
                    sm_obj = json.loads(sm_txt)
                    st = sm_obj.get("status")
                    if st not in ("captured", "missing"):
                        add_err("V2_SEALED_SESSION_STATUS_INVALID", str(smeta_f), f"非法 session status: {st!r}")
                    elif st == "captured":
                        tname = sm_obj.get("transcript_file")
                        tf = smeta_f.parent / str(tname or "")
                        if not tname or not tf.is_file():
                            add_err("V2_SEALED_TRANSCRIPT_MISSING", str(tf), f"{cid} status=captured 但缺少脱敏会话文件")
                        else:
                            tbytes = tf.read_bytes()
                            if sm_obj.get("redacted_sha256") != hashlib.sha256(tbytes).hexdigest():
                                add_err("V2_SEALED_TRANSCRIPT_SHA_MISMATCH", str(tf), f"{cid} 脱敏会话文件 SHA-256 不一致")
                            leaked_t = _scan_text_for_tokens(tbytes.decode("utf-8", errors="ignore"), sens_tokens)
                            if leaked_t:
                                add_err(
                                    "V2_SEALED_TRANSCRIPT_LEAK",
                                    str(tf),
                                    f"脱敏会话日志泄露模型/运行名: {', '.join(leaked_t)}",
                                )
                    else:
                        if not sm_obj.get("warning"):
                            add_warn("V2_SESSION_MISSING_NO_WARNING", str(smeta_f), f"{cid} status=missing 但缺少 warning 说明")
                except Exception as exc:
                    add_err("V2_SEALED_SESSION_META_INVALID", str(smeta_f), f"session_meta.json 解析失败: {exc}")

    # 4. 审计独立客观分缓存目录 leaderboard/objective-cache/
    if pack_dir_only is None and obj_cache_dir.is_dir():
        accepted_fps = objective_cache.accepted_scoring_fingerprints()
        for cf in sorted(obj_cache_dir.glob("*.json")):
            summary["cache_files_checked"] += 1
            try:
                cdata = json.loads(cf.read_text(encoding="utf-8"))
            except Exception as exc:
                add_err("CACHE_JSON_INVALID", str(cf), f"客观缓存 JSON 解析失败: {exc}")
                continue

            run_id = str(cdata.get("run_id") or cf.stem).strip()
            exp_deliv_sha: str | None = None
            proto_f = runs_dir / run_id / "protocol.json"
            if proto_f.is_file():
                try:
                    p = json.loads(proto_f.read_text(encoding="utf-8"))
                    exp_deliv_sha = str(p.get("integrity", {}).get("delivery_sha256", "")).strip() or None
                except Exception:
                    pass

            ok, reason = objective_cache.validate_objective_cache_payload(
                cdata,
                expected_delivery_sha256=exp_deliv_sha,
                accepted_fps=accepted_fps,
                require_payload_sha256=True,
            )
            if not ok:
                add_err("CACHE_INTEGRITY_FAILED", str(cf), f"{cf.name}: {reason}")

    return {
        "ok": len(errors) == 0,
        "summary": summary,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="盲评隔离、封存区完整性与客观分缓存防篡改审计")
    ap.add_argument("--strict", action="store_true", help="发现任何错误时返回退出码 1")
    ap.add_argument("--json", action="store_true", help="以 JSON 格式输出审计报告")
    ap.add_argument("--root", default=str(ROOT), help="基准仓库根目录（默认自动定位）")
    ap.add_argument("--pack-dir", default=None, help="仅审计单个盲评包目录")
    ap.add_argument("--cache-dir", default=None, help="覆盖客观分缓存目录路径")
    args = ap.parse_args(argv)

    rep = run_isolation_audit(
        Path(args.root),
        cache_dir=Path(args.cache_dir) if args.cache_dir else None,
        pack_dir_only=Path(args.pack_dir) if args.pack_dir else None,
    )
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        s = rep["summary"]
        print(
            f"隔离审计结果：ok={rep['ok']} "
            f"(errors={rep['error_count']}, warnings={rep['warning_count']}, "
            f"v2_packs={s['v2_packs_checked']}, legacy_v1_packs={s['legacy_v1_packs_checked']}, "
            f"cache_files={s['cache_files_checked']}, runs={s['runs_checked']})"
        )
        for err in rep["errors"]:
            print(f"  [ERROR][{err['code']}] {err['path']}: {err['message']}")
        for warn in rep["warnings"]:
            print(f"  [WARN][{warn['code']}] {warn['path']}: {warn['message']}")

    if args.strict and not rep["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
