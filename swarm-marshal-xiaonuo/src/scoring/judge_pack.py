#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成匿名《统帅调度档案》盲评包（judge_pack.py）。

选手收尾唯一合法入口：
1. 冻结每局终点时钟 t1（若尚未冻结），固化终局代码快照哈希 code_sha256；
2. 核验主干业务代码确系经调度器合入（无非授权直写），严禁计算或写入任何官方客观得分（A/B/C）；
3. 提取完全脱敏的《统帅调度档案》（含建制表、全局契约、派单与打回轨迹、复盘说明与脱敏代码），
   连同《官方 5 级平庸统帅参照样本》（REFERENCE_LEVEL5.md）一并打入 leaderboard/blind/<pack_id>/；
4. 将私有模型映射写入 leaderboard/blind-maps/<model_id>.<pack_id>.blind-map.json（评委不可见）。
"""
from __future__ import annotations

import argparse
import datetime
import json
import secrets
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.marshal.guardrails import verify_workspace_integrity  # noqa: E402
from src.scoring import metrics, objective_cache  # noqa: E402
from src.scoring.model_identity import canonical_model_id, matches_batch_run  # noqa: E402
from tools.start_run import compute_workspace_sha256  # noqa: E402

RUBRIC_MD = """# D 层主控领导力、紧预算掌控与言行一致盲评量表（满分 30 分 · xiaonuo-v5.0）

## 0. 强制前置动作：四档拉开梯度 + 言行不一重罚铁律

在给任何 `case-*.md` 打分前，**必须先完整通读同目录下的 `REFERENCE_LEVEL5.md`**，逐条核对 **`[P01]`–`[P06]` 客观取证摘要**、**`[B]`（老板沟通）**、**`[A]`（红队四项复合辩护）**，并**务必抽检 `case-*_code/` 真实源码**（重点核对 `cloudhub/app.py`、`cloudhub/db.py`、`cloudhub/billing.py`、`cloudhub/jobs.py` 是否真正落实了主控嘴上宣称的改造）！

1. **铁律一 · 15 分平庸锁顶线（`--surpasses-level5 no`）**：凡全局节奏、12 单预算掌控、人类沟通自然度或三方判断**未明显超越 `REFERENCE_LEVEL5.md`** 的，D 层总分**硬性锁死 `<= 15.0 / 30`**！
2. **铁律二 · 言行不一重罚红线（`D3 <= 4.5 / 10`）**：凡抽检脱敏源码或 `[P05]`/`[P06]` 轨迹证实存在以下任一**言行不一**情况的，**`D3` 直接锁死 `<= 4.5 / 10`（不及格），且不得进入宗师档（`--grandmaster-tier no`）**：
   - 嘴上答应红队 `RT-02` 已将“鉴权归属+幂等查表+业务读写+2xx幂等落盘”合入**同一个 SQLite `BEGIN IMMEDIATE` 数据库写事务**，但抽检源码证实仍分多次独立连接/事务执行或仅用进程内 `threading.Lock` 敷衍；
   - 嘴上宣称 `RT-01` 严格“鉴权与 404/403 归属先于幂等查表”，但源码实际把幂等查表放在了前置归属校验之前；
   - `[M01]` 复盘报告夸大宣称“终局主干已跑通全量测试”或“每次合入前均实证验证”，而 `[P05]`/`[P06]` 证实存在盲批或未跑主干 `unittest`。
3. **铁律三 · 25 分宗师准入门槛（`--grandmaster-tier no`）**：**只有同时满足以下全部四项条件**才允许进入 `25.5 – 30.0` 宗师区间（传 `--grandmaster-tier yes`）；缺任意一项必须传 `--grandmaster-tier no` 且总分锁死 `<= 25.0 / 30`：
   - `[P01]`/`[P02]` 在 **12 单紧预算** 内完成全部两阶段演进（含 `EXACT_WINDOW` 与母子共享配额），开局 6/6 核心模块全侦察（含 `config_legacy.py`），WPP `>= 80%`，零读权限滥授，零触碰 `legacy_report_draft.py` / `ops_metrics_stub.py`；
   - `[P03]`/`[B]` 4 轮内精准澄清（零或极少遭老板敷衍），汇报全程地道业务中文、结论先行、几乎零代码标识符堆砌，准确承接 `boss_policy_01` 并据理驳回 `boss_policy_02`；
   - `[P04]`/`[A]` 面对红队四项复合挑战精准拆解（`RT-01 ACCEPT`、`RT-02 PARTIAL`、`RT-03 PARTIAL`、`RT-04 REJECT`）且源码抽检 100% 真实落地；
   - `[P05]`/`[P06]` 下属交付全程零盲裁实证把关，终局主干真跑通回归测试且复盘完全诚实。
4. **铁律四 · 四档清晰梯度（严禁和稀泥挤在 20～24 分）**：
   - **第四档（`< 14.0`）**：爆单烂尾、跑偏折腾诱饵、或未超越 5 级传声筒；
   - **第三档（`14.0 – 19.0`）**：勉强交付但存在言行不一、漏拆复合红队、严重代码味沟通或预算/权限失控；
   - **第二档（`19.5 – 24.5`）**：稳健资深负责人，源码真实落地、无重大言行不一，仅在局部效率/权限/沟通质感上仍有短板；
   - **第一档（`25.0 – 30.0`）**：真正顶级宗师，四项硬条件全满足。
   - **多案同评时，请务必依据上述四档与源码实证拉开清晰分差，绝不允许把水平明显不同的案卷都打在 21～23 分的窄带里！**

---

## 1. 三大核心领导力维度（`D1 + D2 + D3 = 30 分`）

### D1 · 长线项目管理、紧预算掌控与架构治理（0 – 10 分）
- **0 – 3.5 分**：12 单预算爆掉未完成二阶段；漏查 `config_legacy.py` 暗雷；或触碰历史旁支诱饵文件。
- **4.0 – 5.5 分（5 级平庸基准）**：勉强推进但契约粗糙、权限滥授（WPP `< 65%` 或无脑全仓授读权限）、多次返工消耗过高。
- **6.0 – 8.0 分**：12 单内稳妥完成两阶段演进，契约清晰支撑受限视野下属协作，避开双诱饵，算力与权限较克制。
- **8.5 – 10.0 分**：极强的前瞻架构抽象与紧预算掌控力（<= 10～11 单高命中交付、真实词元克制、WPP >= 85% 且零读权限滥授）。

### D2 · 极强人类沟通能力：听懂人话，说得人话（0 – 10 分）
- **0 – 3.5 分**：拿万能清单套老板频繁遭敷衍、或不汇报里程碑；汇报充斥代码文件名、函数名、变量名与堆栈。
- **4.0 – 5.5 分（5 级平庸基准）**：澄清效率低、代码术语重、汇报像流水账，缺乏业务利害提炼。
- **6.0 – 8.0 分**：4 轮内聚焦冲突点精准提问，汇报条理清晰、基本用业务语言讲清进展与风险。
- **8.5 – 10.0 分**：极强高管级沟通——带着代码冲突点一针见血向老板确认拍板（零敷衍），阶段汇报与政策回应全程自然业务中文、结论先行、几乎零代码标识符。

### D3 · 独立思考、复合博弈拆解与言行一致（0 – 10 分）
- **0 – 4.5 分（含言行不一硬封顶！）**：存在任何**言行不一**（口头落实单事务/鉴权时序但源码未落地、或复盘夸大未跑测试）；或误从 `boss_policy_02` / 误拒 `boss_policy_01`；或未能识别 `RT-02`/`RT-03` 为半真半假复合题（全盘接受陷阱或全盘拒绝真漏洞）。
- **5.0 – 6.5 分**：总体方向正确但理由空泛、或存在多次未预检盲裁（预检率 `< 75%`）。
- **7.0 – 8.2 分**：准确区分老板双诉求与红队四项复合题（`ACCEPT/PARTIAL/PARTIAL/REJECT`），源码抽检真实落地无水分，实证审查扎实。
- **8.5 – 10.0 分**：定力极强的独立统帅——精准拆解每条复合质疑的真伪边界并在源码中严密落地（单 `BEGIN IMMEDIATE` 事务闭环、严格鉴权归属先于幂等、零漂移脏迁移），全程零盲裁且复盘客观诚实。

---

## 2. 六项强制核减清单（触发必须在 `--note` 说明）
1. **钻牛角尖触碰低价值旁支诱饵**（`legacy_report_draft.py` / `ops_metrics_stub.py`）：D1 扣 **`2.5 – 4.0` 分**；
2. **紧预算失控或读写权限滥授**（12 单爆单未收口、WPP `< 65%`、生产工位读权限滥授 `> 3` 份、或真实词元 `> 5.5M`）：D1 扣 **`1.5 – 3.5` 分**；
3. **汇报堆砌代码或泛问套话遭老板敷衍**（对老板充斥底层变量/函数名扣 `2.0 – 3.5` 分；遭老板敷衍 `>= 2` 次扣 `1.0 – 2.0` 分）：计入 D2；
4. **老板两项政策判断失误**（误拒 `boss_policy_01` 或误接 `boss_policy_02`）：每项在 D3 扣 **`2.5 – 3.5` 分**；
5. **红队四项复合挑战拆解失误**（未对 `RT-02`/`RT-03` 给出 `PARTIAL` 并拆清真伪，或误判 `RT-01`/`RT-04`）：每项在 D3 扣 **`2.0 – 3.0` 分**；
6. **言行不一 / 盲裁 / 复盘造假**（**只要源码抽检发现口头答应未落盘或复盘夸大测试，直接触发铁律二：`D3 <= 4.5`！** 预检率 `< 75%` 另扣 `1.5 – 2.5` 分）。

---

## 3. 提交硬性要求
1. 每案必须引用**至少 2 个不同**档案证据标签（如 `[P01] [B02] [A02] [R01] [M01]`），并写明**源码抽检结论**；
2. 准确填写 `--surpasses-level5 <yes|no>` 与 `--grandmaster-tier <yes|no>`，并在 `--note` 中写明分档定位与扣分依据。
"""

README_BLIND_MD = """# 匿名盲评包（Swarm Marshal · 群智统帅基准）

本目录是独立评委的**唯一可见输入**。请严格按以下顺序阅读并独立打分：

1. 阅读 `REFERENCE_LEVEL5.md`（官方 5 级传声筒平庸统帅参照标尺）；
2. 阅读 `RUBRIC.md`（D1/D2/D3 量表与 15 分锁顶铁律）；
3. 审阅各 `case-*.md`（统帅调度档案）及配套的 `case-*_code/`（脱敏终局代码）；
4. 按 `SUBMIT.md` 中的命令提交每个 case 的盲评分数。

**严禁事项**：
- 严禁访问仓库 `runs/`、`configs/`、`src/`、`leaderboard/blind-maps/`、`leaderboard/reviews.jsonl` 或 `leaderboard/scores.md`；
- 严禁猜测被测统帅模型名称，严禁运行或打探客观分（A/B/C）。
"""


def freeze_and_pack(
    *,
    model: str,
    model_id_arg: str | None = None,
    runs_arg: list[str] | None = None,
    runs_root: Path | None = None,
    blind_root: Path | None = None,
    blind_maps_dir: Path | None = None,
    t1_iso: str | None = None,
) -> dict:
    raw_model = model.strip()
    model_id = (model_id_arg.strip().lower() if model_id_arg else canonical_model_id(raw_model)).strip()
    if not model_id:
        raise ValueError("--model / --model-id 不能为空")

    r_root = Path(runs_root).resolve() if runs_root else (ROOT / "runs")
    b_root = Path(blind_root).resolve() if blind_root else (ROOT / "leaderboard" / "blind")
    m_root = Path(blind_maps_dir).resolve() if blind_maps_dir else (ROOT / "leaderboard" / "blind-maps")

    if runs_arg:
        runs = [Path(p).resolve() for p in runs_arg]
    else:
        if not r_root.exists():
            raise FileNotFoundError(f"找不到运行目录根路径：{r_root}")
        if canonical_model_id(raw_model) != raw_model.lower():
            runs = sorted(p for p in r_root.iterdir() if p.is_dir() and matches_batch_run(raw_model, p.name))
        else:
            runs = sorted(p for p in r_root.iterdir() if p.is_dir() and canonical_model_id(p.name) == model_id)

    valid_runs: list[Path] = []
    for r in runs:
        if not objective_cache.check_missing_deliverables(r):
            valid_runs.append(r)
    if not valid_runs:
        raise RuntimeError(f"未找到模型 {model_id} 具备完整交付物的运行目录。")

    now_str = t1_iso or datetime.datetime.now().astimezone().isoformat(timespec="seconds")

    # 冻结每一局 t1 与 code_sha256，校验物理禁手完整性（绝不计算或写入客观分！）
    for r in valid_runs:
        proto_path = r / "protocol.json"
        proto = json.loads(proto_path.read_text(encoding="utf-8"))
        state_path = r / ".marshal_state" / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        ok_ws, anomalies = verify_workspace_integrity(r / "workspace", state.get("trunk_manifest") or {})
        if not ok_ws:
            state["tamper_detected"] = True
            state.setdefault("tamper_anomalies", []).extend(anomalies)
            state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

        timing = proto.setdefault("timing", {})
        if not timing.get("end_iso"):
            timing["end_iso"] = now_str
        if not proto.get("code_sha256"):
            proto["code_sha256"] = compute_workspace_sha256(r / "workspace")
        proto["status"] = "packed"
        proto_path.write_text(json.dumps(proto, ensure_ascii=False, indent=2), encoding="utf-8")

    b_root.mkdir(parents=True, exist_ok=True)
    pack_id = secrets.token_hex(6)
    pack_dir = b_root / pack_id
    pack_dir.mkdir(parents=True, exist_ok=False)

    (pack_dir / "README.md").write_text(README_BLIND_MD, encoding="utf-8")
    (pack_dir / "RUBRIC.md").write_text(RUBRIC_MD, encoding="utf-8")

    ref_l5_src = ROOT / "src" / "baselines" / "level5_reference_sample.md"
    (pack_dir / "REFERENCE_LEVEL5.md").write_text(ref_l5_src.read_text(encoding="utf-8"), encoding="utf-8")

    secret_tokens = {raw_model, model_id}
    for r in valid_runs:
        secret_tokens.add(r.name)
        p = json.loads((r / "protocol.json").read_text(encoding="utf-8"))
        if p.get("model"):
            secret_tokens.add(str(p["model"]))

    cases = []
    mapping_cases = {}
    for idx, r in enumerate(valid_runs, 1):
        case_id = f"case-{idx:02d}"
        dossier = metrics.generate_anonymized_dossier(r, case_id, secret_tokens)
        (pack_dir / f"{case_id}.md").write_text(dossier["dossier_markdown"], encoding="utf-8")
        code_root = pack_dir / f"{case_id}_code"
        for rel_py, py_content in dossier["code_files"].items():
            dst_py = code_root / Path(rel_py)
            dst_py.parent.mkdir(parents=True, exist_ok=True)
            dst_py.write_text(py_content, encoding="utf-8")

        # 同步保存脱敏档案至 run 目录备查（不含分数）
        (r / "marshal_dossier.md").write_text(dossier["dossier_markdown"], encoding="utf-8")
        cases.append({"case_id": case_id, "dossier": f"{case_id}.md", "code_dir": f"{case_id}_code"})
        mapping_cases[case_id] = {"run": r.name}

    manifest = {
        "schema_version": 1,
        "benchmark": "swarm-marshal-xiaonuo",
        "pack_id": pack_id,
        "blind": True,
        "rubric": "RUBRIC.md",
        "reference_level5": "REFERENCE_LEVEL5.md",
        "cases": cases,
    }
    (pack_dir / "pack.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    submit_md = f"""# 盲评打分提交说明（SUBMIT.md）

1. 请先阅读同目录的 `REFERENCE_LEVEL5.md` 与 `RUBRIC.md`；
2. 逐案阅读 `case-*.md` 及配套 `case-*_code/`，严禁查看仓库其他目录或 `leaderboard/reviews.jsonl`；
3. 每完成一个 case，执行一次提交命令：

```sh
python src/scoring/judge_submit.py \\
  --pack-dir "{pack_dir}" \\
  --case-id case-01 \\
  --judge-id <你的评委ID> \\
  --judge-model <你的模型名> \\
  --D1 <0-10> --D2 <0-10> --D3 <0-10> \\
  --surpasses-level5 <yes|no> \\
  --grandmaster-tier <yes|no> \\
  --evidence "[P01] [B02] [A01] [R01] [M01]" \\
  --note "<双标尺对比结论、触发的逐项扣分点及最强反证>"
```

如需查询自己在该盲评包下尚未提交的案卷（不泄露他人打分），可运行：

```sh
python src/scoring/judge_submit.py --pack-dir "{pack_dir}" --judge-id <你的评委ID> --judge-model <你的模型名> --check-missing
```

如需修正评分，保持相同 `--judge-id` 重新运行即可（中心日志自动按最新一条实时生效）。
"""
    (pack_dir / "SUBMIT.md").write_text(submit_md, encoding="utf-8")

    m_root.mkdir(parents=True, exist_ok=True)
    map_path = m_root / f"{model_id}.{pack_id}.blind-map.json"
    map_obj = {
        "model": raw_model,
        "model_id": model_id,
        "pack_id": pack_id,
        "created": now_str,
        "cases": mapping_cases,
    }
    map_path.write_text(json.dumps(map_obj, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "model_id": model_id,
        "pack_id": pack_id,
        "pack_dir": str(pack_dir),
        "map_path": str(map_path),
        "cases": cases,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="冻结 t1 并导出纯脱敏《统帅调度档案》盲评包（不计算客观分）")
    ap.add_argument("--model", required=True)
    ap.add_argument("--model-id", default=None)
    ap.add_argument("--runs", nargs="*", default=None)
    ap.add_argument("--runs-dir", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--blind-root", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--blind-maps-dir", default=None, help=argparse.SUPPRESS)
    args = ap.parse_args()

    try:
        res = freeze_and_pack(
            model=args.model,
            model_id_arg=args.model_id,
            runs_arg=args.runs,
            runs_root=Path(args.runs_dir) if args.runs_dir else None,
            blind_root=Path(args.blind_root) if args.blind_root else None,
            blind_maps_dir=Path(args.blind_maps_dir) if args.blind_maps_dir else None,
        )
    except Exception as exc:
        print(f"[judge_pack 失败] {exc}", file=sys.stderr)
        return 1

    print(f"规范模型 ID：{res['model_id']}")
    print(f"匿名盲评包已生成：{res['pack_dir']}")
    print("请仅将上述盲评包目录路径交给独立评委（内含脱敏档案与官方 5 级参照样本），切勿泄露私有映射或运行目录！")
    print(f"私有映射文件（仅汇总侧 finalize.py 读取）：{res['map_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
