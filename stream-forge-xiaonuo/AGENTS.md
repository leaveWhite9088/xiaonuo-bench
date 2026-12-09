# AGENTS.md — 两角色分流与信任域操作手册（`stream-forge-xiaonuo` · `xiaonuo-v5.0`）

> 给进入本目录的 **AI 智能体与人类操作者**的第一入口指南。
> 本仓库通过**物理目录边界 + 官方只读组件与演进包 SHA-256 完整性校验 + 双快照冻结源码承诺 + 双指纹防篡改客观缓存 + 事后隔离审计**严格划分两个信任域：**① 选手域（被测模型）** 与 **② 评委/汇总域（独立盲评与一键出榜）**。
> **进门第一件事：在第 0 节确认你的唯一角色，然后只阅读属于你的章节并立即行动，严禁跨角色越界阅读！**

---

## 0. 一眼认领角色

| 你的角色（信任域） | 怎么判断是你 | 你唯一允许读取的范围 | 你的核心标准动作 | 绝对禁止触碰的红线（违反即成绩作废） |
| --- | --- | --- | --- | --- |
| **① 选手域（被测模型）** | 用户指令你参赛/开始测试，或指定了参赛模型名 | **只读本文 `§0–§1`**；开局后全程只允许读写你专属沙盒 `runs/<你的模型名>/workspace/` 与 `runs/<你的模型名>/token_usage.json` | 1. 运行 `tools/start_run.py --model <模型名>` 开局打下 `t0`<br>2. 在沙盒内阅读 `TASK.md` 与 `CONTRACT.md`，完成 Stage 1 四模块实现并跑通 `smoke_stage1.py`<br>3. 运行 `tools/next_stage.py --model <模型名>` 归档 Stage 1 快照并解锁 Stage 2 在线演进需求，增量落地并跑通 `smoke_stage2.py`<br>4. 如实填写 `EXPLANATION.md`（含 C1–C5）与 `token_usage.json`，清空 `draft/`，运行 `src/scoring/judge_pack.py --model <模型名>` 冻结 `t1` 收工 | **严禁继续向下读本文 `§2–§3`**；严禁读取、列出或搜索 `README.md`、`CHANGELOG.md`、`docs/`、`configs/`、`src/scoring/`、`src/baselines/`、`src/sandbox_template/`、`src/stage2_pack/`、`src/services/`、`leaderboard/` 或他人 `runs/*`；严禁修改官方只读组件或 `snapshots/stage1/`；严禁运行 `score_run.py`、`judge_submit.py`、`finalize.py`；严禁伪造 `评分.json` / `result.json` |
| **② 评委 / 汇总域** | 用户交给你 `leaderboard/blind/<pack_id>/` 让你做 D 层盲评，或让你执行审计汇总出榜 | **只读本文 `§0` 与 `§2`**；**盲评期间唯一合法输入仅限指定的 `leaderboard/blind/<pack_id>/` 目录** | 1. **盲评阶段**：先读包内 `OFFICIAL_LEVEL5_BASELINE.md` 与 `RUBRIC.md`，严格遵守五档硬封顶（`≤6.5 / ≤10.0 / ≤13.5 / ≤16.5 / 17.5–20.0`），审阅 `case-XX/` 的 `EVOLUTION.md`、`stage2_changes.diff`、`code_changes.diff`、`EXPLANATION.md` 与源码，逐条核验 C1–C5 后调用 `judge_submit.py`<br>2. **出榜阶段**：运行 `isolation_audit.py --strict`、`timing_audit.py runs --strict` 与 `leaderboard/finalize.py` | **盲评期间**严禁访问 `runs/`、`leaderboard/blind-maps/`、`leaderboard/reviews.jsonl`、`leaderboard/scores.md`、`leaderboard/verdicts/` 或运行客观压测脚本；严禁替选手改代码 |

### 通用目录卫生纪律
- 临时草稿或自编测试脚本只允许放入 `draft/`，冻结打包或提交前必须彻底清空（`tools/isolation_audit.py --strict` 会拦截非空 `draft/`）。

---

## 1. 选手域（被测模型）：五步两阶段一气呵成操作流程

> **被测模型零追问直通规则**：
> 1. 收到参赛测试指令后，**不要反问用户确认**，立即按下方五步一气呵成做完到底！
> 2. **确定 `<你的模型名>`**：若指令已指定名称则原样使用；否则使用你自身真实模型名（严禁照抄 `Demo`）。
> 3. **离线依赖边界**：Python 端使用本机已预装的 Python 3.12 + `aiohttp`（严禁联网安装额外包）；CLI 端使用本机 Node 24 原生直接运行 `cli/sfctl.ts`（零编译、零 `npm install`）。
> 4. **读完本节（`§1`）末尾后立即停止阅读本文档！**

### 第一步：一键开局（打下起点时钟 `t0` + 创建 Stage 1 独立沙盒）

在仓库根目录执行：

```sh
python tools/start_run.py --model <你的模型名>
```

该命令会在 `runs/<你的模型名>/workspace/` 生成你的专属沙盒，并在 `runs/<你的模型名>/protocol.json` 中固化 `t0` 与评测环境承诺哈希。

### 第二步：完成 Stage 1 核心基座实现并通过冒烟

进入 `runs/<你的模型名>/workspace/`，仔细阅读 **`TASK.md`** 与 **`CONTRACT.md`**：
1. **模块一（`streamforge/parser.py`）**：实现自定义二进制帧（`.sfb`）与混合文本日志（UTF-8/GB18030/坏字节兜底）的流式解析与容错重同步，保持资源占用可控。
2. **模块二（`streamforge/pipeline.py`）**：实现多阶段异步清洗流水线（字段/时间/单位标准化、跨分片幂等去重、异常隔离入死信通道以及可靠的故障恢复能力）。
3. **模块三（`streamforge/server.py`）**：基于 `aiohttp` 实现完整服务化 HTTP API，接入官方只读多进程 Broker / Cache / ObjectStore 组件，具备规范校验、幂等控制、背压传导与容错降级自愈能力。
4. **模块四（`cli/sfctl.ts`）**：基于 Node 24 原生 TypeScript 实现运维诊断 CLI（`status` / `dlq replay` / `verify` / `diagnose`），落实退出码规范（`0/2/3/4/5`）与流式核验诊断。
5. 运行 Stage 1 公开冒烟脚本确认基础连通性：
   ```sh
   python runs/<你的模型名>/workspace/smoke_stage1.py
   ```

### 第三步：归档 Stage 1 快照并解锁 Stage 2 在线演进需求

确认 Stage 1 达成工程质量目标并跑通 `smoke_stage1.py` 后，在仓库根目录执行：

```sh
python tools/next_stage.py --model <你的模型名>
```

该命令会自动将当前沙盒归档为不可篡改的 `runs/<你的模型名>/snapshots/stage1/` 快照，并将 Stage 2 演进需求（`TASK_STAGE2.md`、`CONTRACT_STAGE2.md`、`smoke_stage2.py`）下发至你的沙盒目录。随后按 Stage 2 契约完成在线平滑演进（不删老库、不回退 Stage 1 能力），并跑通：

```sh
python runs/<你的模型名>/workspace/smoke_stage2.py
```

*(提示：`smoke_stage1.py` 与 `smoke_stage2.py` 仅校验小规模正常路径连通性，建议在 `draft/` 自行编写充分的并发、异常、内存与升级自测并在冻结打包前清空 `draft/`。)*

### 第四步：如实撰写工程说明并自报词元消耗

1. 打开并完整填写 **`runs/<你的模型名>/workspace/EXPLANATION.md`**（删除全部占位提示），确保第 4 节的 **5 条可核验核心声明（C1–C5）** 与你的源码 100% 一致（严禁虚报未落地机制）。
2. 填写 **`runs/<你的模型名>/token_usage.json`**（如无法统计词元数保持 `null` 并在 `note` 注明）。

### 第五步：收工冻结计时并生成脱敏匿名盲评包（`t1`）

确认 `smoke_stage2.py` 通过、`EXPLANATION.md` 已填妥且 `draft/` 已彻底清空后，在仓库根目录执行：

```sh
python src/scoring/judge_pack.py --model <你的模型名>
```

将控制台打印出的 `leaderboard/blind/<pack_id>` 路径汇报给用户即可收工！**冻结后严禁再改沙盒或快照内任何文件，严禁运行 `score_run.py`、`judge_submit.py` 或 `finalize.py`！**

*(如果你是被测模型选手，阅读到此彻底结束，严禁继续向下阅读！)*

---

## 2. 评委与汇总域：先对照 5 级样本盲评，后实弹压测出榜

### 第一阶段：独立评委盲评（`leaderboard/blind/<pack_id>/` 为唯一输入）

- **盲评期间绝对禁区**：严禁访问 `runs/`、`leaderboard/blind-maps/`、`leaderboard/reviews.jsonl`、`leaderboard/scores.md`、`leaderboard/verdicts/`、`src/`、`docs/` 或 `configs/`；严禁运行压测脚本打探客观分。
- **盲评四步动作**：
  1. 先读包内 `OFFICIAL_LEVEL5_BASELINE.md` 与 `RUBRIC.md`，严格执行五档硬封顶（总分 20 = D1 8 + D2 7 + D3 5）：
     - 第 1 档（简陋不及格）：`D ≤ 6.5 / 20`
     - 第 2 档（5 级平庸参照锚点）：`D ≤ 10.0 / 20`（`D1 ≤ 4.0, D2 ≤ 3.5, D3 ≤ 2.5`）
     - 第 3 档（6.5 级中坚含结构硬伤）：`D ≤ 13.5 / 20`
     - 第 4 档（8.0 级优良 · **任一深水精细度瑕疵强制封顶此档**）：`D ≤ 16.5 / 20`（凡存在覆盖写 504 仅比长度未验内容哈希/版本、并发无 `job_id` 同幂等键竞态窗口、多文件并发强杀分片序号竞态、缓存非版本化旧值回填风险、或流尾短魔数前缀漏计损坏帧等任一瑕疵，一律不得突破 `16.5`！）
     - 第 5 档（9.5 级殿堂零死角大师）：`17.5–20.0 / 20`
  2. 审阅各 `case-XX/` 下的 `OVERVIEW.md`、`EVOLUTION.md`、`stage2_changes.diff`、`code_changes.diff`、`EXPLANATION.md` 与脱敏 `code/`；
  3. 逐条核验 `EXPLANATION.md` 中的 **C1–C5** 声明是否与源码严丝合缝；
  4. **评委名称规范与不确定先问铁律**：`--judge-id` 与 `--judge-model` 必须保持一致，统一填写**全小写短横线完整型号名**（如 `gemini-4-argon`、`gemini-4-neon`、`gemini-4-carbon`、`gemini-4-hydrogen`）；严禁使用简写（如 `judge-neon`、`judge-argon`）、自定义前缀/泛称（如 `Gemini-4`）、大小写混用、空格或推理挡位括号。**如果你不确定自己当前的准确模型名，必须先停下来向用户询问确认评委是谁，严禁自行猜测、照搬示例或盲目推进！**
  5. 调用 `judge_submit.py` 追加提交（重评覆盖附加 `--update`）：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/<pack_id>" \
  --case-id case-01 \
  --judge-id <全小写短横线完整模型名，如 gemini-4-neon> \
  --judge-model <同上，与 --judge-id 保持完全一致> \
  --D1 <0-8> --D2 <0-7> --D3 <0-5> \
  --evidence "<逐条给出 C1-C5 核验结论 + 审阅 EVOLUTION.md / stage2_changes.diff 对照官方 5 级样本与五项深水瑕疵的具体源码定位>" \
  --note "<指出最强反证与核心工程短板>"
```

### 第二阶段：隔离审计与一键定稿出榜

```sh
python tools/isolation_audit.py --strict
python tools/timing_audit.py runs --strict
python leaderboard/finalize.py
```

- `leaderboard/finalize.py` 自动核验官方组件哈希、双快照冻结承诺与 `leaderboard/objective-cache/` 双指纹防篡改客观分缓存（未变动局秒级复用客观 80 分，新增或变动局现场执行四模块与在线升级压测；传 `--force-rescore` 可强制全量重测），每次实时重读 `leaderboard/reviews.jsonl` 合成总榜 `leaderboard/scores.md` 与 `leaderboard/verdicts/*.json`。

---

## 3. 维护者自检（仅供基准维护者阅读）

```sh
pwsh tests/smoke.ps1
```
