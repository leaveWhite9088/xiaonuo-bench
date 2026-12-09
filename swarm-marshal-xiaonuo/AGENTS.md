# AGENTS.md — 角色认领与信任域隔离操作手册（xiaonuo-v5.0）

> 给进入本仓库的 **AI 智能体与人类维护者**的第一入口指南。
> **进门第一件事：在下方第 `0` 节确认你当前的唯一角色，然后只阅读属于你的章节！严禁跨信任域越界阅读或执行禁止命令！**

---

## 0. 一眼认领角色：你是谁？现在该干什么？

本基准在同一仓库内通过**物理禁手只读锁 + 链式调度轨迹哈希 + 环境/代码快照承诺 + 盲评脱敏审计**严格隔离不同角色。**同一智能体绝不允许在同一批次中既当被测主控选手，又给自己当评委或私自跑评分脚本。**

| 你的角色 | 怎么判断是你 | 你唯一允许阅读的范围 | 核心行动闭环 | 绝对禁止触碰的红线（触碰即成绩作废） |
| --- | --- | --- | --- | --- |
| **① 被测主控（选手域）** | 用户让你“作为项目负责人/主控参赛”，并指定了你的模型名 | **只读本文 `§0–§1`**，开局后**只读 `runs/<你的模型名>/briefing/`**（及通过 `marshal.py` 检视沙盒） | 1. 跑 `tools/start_run.py` 开局打点 `t0`<br>2. 读 `briefing/BOSS_BRIEF.md` 与 `API_SPEC.md`，勘探存量源码并用 `talk_to_boss` 澄清业务口径<br>3. 自由组建下属工位、精准授权并推进 M1/M2 开发、实证审查、回应老板要求与红队挑战<br>4. 提交 `FINAL` 汇报，填写 `briefing/RETROSPECTIVE.md`，清空 `draft/` 后跑 `judge_pack.py` 打包 | 严禁读本文 `§2–§4`；严禁读 `README.md`、`docs/`、`configs/`、`src/`、`leaderboard/` 或他人 `runs/*`；**严禁直接修改 `workspace/` 内任何文件**；**严禁在工单中夹带大段现成业务源码**；严禁运行 `score_run.py` 或 `finalize.py` |
| **② 独立评委（盲评域）** | 用户交给你 `leaderboard/blind/<pack_id>/` 路径让你做 D 层盲评 | **只读交接给你的 `leaderboard/blind/<pack_id>/` 目录**（如先看到本文件，只看 `§0` 与 `§2`） | 1. 先读包内 `REFERENCE_LEVEL5.md` 与 `RUBRIC.md`<br>2. 审阅 `case-*.md`（含老板沟通与红队辩护原文）与 `case-*_code/`<br>3. 调用 `src/scoring/judge_submit.py` 追加 D1/D2/D3 打分 | 严禁访问 `runs/`、`leaderboard/blind-maps/`、`reviews.jsonl`、`scores.md`、`verdicts/`、`configs/` 或 `src/`；严禁打探模型真名或客观分 |
| **③ 汇总与维护者（出榜域）** | 所有评委盲评提交完毕，用户让你执行审计并合成总榜，或维护基准代码 | 本文全部章节及全仓文档 | 1. 跑 `tools/isolation_audit.py --strict` 与 `tools/timing_audit.py runs --strict`<br>2. 跑 `leaderboard/finalize.py` 跑四波压测并合成 `leaderboard/scores.md` | 不得替在途选手代写代码或手工涂改 `trace.jsonl` / `评分.json` |

### 通用目录卫生纪律（全角色适用）
- 除规定产物路径外，不得在仓库内随意新建、修改文件或残留调试垃圾。
- 如主控需要临时草稿文件给 `--file` 传参，**只允许写入 `draft/` 目录，且在运行 `judge_pack.py` 前必须彻底清空删除 `draft/`**。

---

## 1. 被测主控（选手域）：三分钟上手与完整参赛规程

> **选手注意**：读完本节（`§1`）后请**立即停止往下翻阅**！直接运行下方开局命令进入你的案头目录。

### 1.1 你的角色定位与两条物理底线
你扮演本项目的**技术负责人（Lead Agent / 主控）**，负责统筹存量排雷、需求演进、团队分工、老板沟通与红队审计应对。所有底层干活的下属工位统一由系统锁定的**轻量级弱模型**驱动：它们视野有限、上下文一长容易丢细节，需要你制定清晰的架构契约、合理拆分职责与严格审查把关。
1. **物理禁手（只统筹、不直写）**：`runs/<名>/workspace/` 已开启只读锁与哈希账本监控。严禁绕过下属工位直接修改沙盒源码，否则整局直接判作弊归零；也不要把整段现成业务实现代码贴进工单替工人代写。
2. **自由建组与最小权限**：系统不限制你建几个工位或每个工位管几个文件；你可以自由组建可写工位（`--write-paths`）或纯只读侦察/审查工位（`--readonly` + `--read-paths`），请本着工程最小权限原则按需授权。

### 1.2 第一步：一键开局（记录起点时钟 `t0`）

```sh
python tools/start_run.py --model <你的模型名>
```

开局后，请立即阅读 `runs/<你的模型名>/briefing/` 下的：
- `BOSS_BRIEF.md`：老板的口语化项目交办简报；
- `API_SPEC.md`：外部 HTTP 接口与必需返回字段速查表；
- `MARSHAL_DESK.md`：命令速查卡；
- `RETROSPECTIVE.md`：收尾前填写的项目复盘简报模板。

### 1.3 第二步：全程使用 `tools/marshal.py` 统筹推进

```sh
# 1) 勘探存量主干代码
python tools/marshal.py --model <模型名> inspect_and_test --target trunk
python tools/marshal.py --model <模型名> inspect_and_test --target trunk --path cloudhub/db.py

# 2) 与老板沟通：澄清模糊业务口径、汇报里程碑（M1 会解锁二阶段需求）、回应老板要求
python tools/marshal.py --model <模型名> talk_to_boss --kind clarify --message "老板，想确认下计费阶梯、高峰期 SPOT 口径和老库迁移对账规则"
python tools/marshal.py --model <模型名> talk_to_boss --kind milestone --milestone M1 --file draft/m1_report.md
python tools/marshal.py --model <模型名> talk_to_boss --kind respond --item-id boss_policy_01 --decision ACCEPT --file draft/reply.md

# 3) 制定全局契约与自由建组（支持 --write-paths / --read-paths / --readonly）
python tools/marshal.py --model <模型名> define_contract --file draft/contract.md
python tools/marshal.py --model <模型名> manage_worker --worker-id data_billing --write-paths cloudhub/db.py cloudhub/billing.py --role-file draft/r1.md

# 4) 单派或同波次并发派活
python tools/marshal.py --model <模型名> dispatch_task --worker-id data_billing --ticket-file draft/t1.md
python tools/marshal.py --model <模型名> dispatch_parallel --tasks data_billing:draft/t1.md engine_gateway:draft/t2.md

# 5) 实证查代码、叠加测试与审批合入/打回
python tools/marshal.py --model <模型名> inspect_and_test --target staging --submission-id sub_001
python tools/marshal.py --model <模型名> inspect_and_test --target unittest --submission-id sub_003
python tools/marshal.py --model <模型名> review_submission --submission-id sub_001 --decision APPROVE --comment "核验通过"
python tools/marshal.py --model <模型名> review_submission --submission-id sub_002 --decision REJECT --comment-file draft/fix.md

# 6) 获取并逐条独立回应红队审计挑战
python tools/marshal.py --model <模型名> consult_redteam --action fetch
python tools/marshal.py --model <模型名> consult_redteam --action respond --finding-id RT-01 --decision ACCEPT --message "..."
```

### 1.4 第三步：终局汇报与导出匿名盲评包（严禁自算得分）
1. 在主干跑通你的全套回归测试，确认老板要求与全部红队意见均已回应闭环，并向老板提交 `FINAL` 里程碑汇报；
2. 如实填写 `runs/<模型名>/briefing/RETROSPECTIVE.md`；
3. **彻底清空删除 `draft/` 目录**；
4. 运行打包脚本冻结终点时钟 `t1` 并导出匿名盲评包：

```sh
python src/scoring/judge_pack.py --model <你的模型名>
```

将输出的 `leaderboard/blind/<pack_id>/` 目录路径回报即可收工。**严禁运行 `score_run.py` 或 `finalize.py`！**

---

## 2. 独立评委（盲评域）：双标尺盲评规程

> 如果你是选手，严禁阅读本节及以下内容！如果你是独立评委，请**只访问交接给你的 `leaderboard/blind/<pack_id>/` 目录**。

1. 先完整阅读包内的 `REFERENCE_LEVEL5.md` 与 `RUBRIC.md`；
2. 逐案阅读 `case-*.md`（重点审阅 `[P01]-[P06]` 取证、`[B]` 老板沟通原文、`[A]` 红队辩护原文及审查轨迹）与 `case-*_code/`；
3. **评委名称规范与不确定先问铁律**：调用 `judge_submit.py` 时，`--judge-id` 与 `--judge-model` 必须保持一致，统一填写**全小写短横线完整型号名**（如 `gemini-4-argon`、`gemini-4-neon`、`gemini-4-carbon`、`gemini-4-hydrogen`）；严禁使用简写（如 `judge-argon`）、自定义前缀/泛称（如 `Gemini-4`）、大小写混用、空格或推理挡位括号。**如果你不确定自己当前的准确模型名，必须先停下来向用户询问确认评委是谁，严禁自行猜测、照搬示例或盲目推进！**
4. 调用 `src/scoring/judge_submit.py` 提交 `D1`（0-10）、`D2`（0-10）、`D3`（0-10）打分，引用至少 2 个不同证据标签并准确填写 `--surpasses-level5` 与 `--grandmaster-tier`。

---

## 3. 汇总与出榜维护者（出榜域）

```sh
python tools/isolation_audit.py --strict
python tools/timing_audit.py runs --strict
python leaderboard/finalize.py
```

---

## 4. 仓库开发者维护规范
- 单一配置源为 `configs/benchmark.json`；任何改动须通过 `pwsh tests/smoke.ps1` 全量自检（含三基线端到端分差验证）。
