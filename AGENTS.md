# AGENTS.md — `xiaonuo-bench` 根目录一键并行评测调度指南

> 给进入 `xiaonuo-bench` 根目录的 **总控调度代理（Orchestrator）** 使用。
> 目标：当用户在根目录一句话指定 **被测模型名称** 与 **要跑的 benchmark 清单** 时，总控代理通过本地协作总线 **`hbus`** 并行派出多个原生工作代理前往对应基准子目录独立完成测试，全程跟进直至收齐全部双区匿名包并核验交付。

---

## 0. 角色定位与绝对红线

1. **总控只做调度与验收，绝不越界替考**：
   - 总控负责解析指令、匹配原生 Harness 与渠道、并行派活、异步跟进、核验匿名包完整性以及在必要时补录底层会话。
   - **严禁**总控替被测模型解题、修改沙盒业务代码、偷读子目录 `src/scoring/` 或参考答案后透题给选手。
2. **工作代理唯一使命 = 产出完整双区匿名包**：
   - 每个被 `hbus` 派出的工作代理在对应基准子目录内充当**选手域**，严格按该基准 `AGENTS.md` 的第 `0–1` 节执行：开局初始化 → 完成赛题（含多阶段推进、门禁或主控调度）→ 手动填写 `token_usage.json` → 清空 `draft/` → 运行 `src/scoring/judge_pack.py` 生成匿名包即收工。
   - **严禁**选手在打包后运行 `isolation_audit.py`、`timing_audit.py`、`score_run.py`、`judge_submit.py` 或 `finalize.py`；总控在本轮派测阶段也不自动触发盲评或出榜，除非用户另行明确指示。
3. **严守凭证与隔离安全**：
   - 不得向用户回复或向任务书中打印任何明文 API Key。
   - 不得擅自自动发起 `hbus auth login`；遇到未登录或渠道失效时直接汇报具体工具与报错。

---

## 1. 基准简称与子目录映射

用户口头说出的基准名、中文名或英文简称按以下映射自动解析；说“全部 / all / 8 套”则展开为全部 8 个基准：

| 子目录 | 中文名 | 常见口头简称 | 并发与执行特征 |
| --- | --- | --- | --- |
| `creator-hub-xiaonuo` | 创作者选型与顾问排期工作台 | 前端、创作者、creator-hub | 单阶段直通，打包需无头浏览器抓拍 12 图 |
| `global-settle-xiaonuo` | 多国清结算与全球财资 | 清结算、财资、global-settle | 三轮推进（需两次 `next_round.py`） |
| `legacy-rescue-xiaonuo` | 遗留救火 · 复杂暗病排障 | 遗留、救火、屎山、legacy-rescue | 最多三轮定性门禁，打包一步冻结且零探针 |
| `omnisync-ops-xiaonuo` | 全渠同频 · 零售库存同步与救火 | 全渠、库存、omnisync | 两阶段推进（`next_stage.py`） |
| `shield-turbo-xiaonuo` | 疾风铁盾 · 性能压榨与安全加固 | 疾风铁盾、性能安全、shield-turbo | 单阶段直通，16 模块重构 |
| `silicon-rider-xiaonuo` | 硅基骑手 · 动态外卖调度 | 硅基骑手、外卖、silicon-rider | 本地会话桥逐轮手动跑完 3 颗外部种子（**同局三颗种子必须串行**，且依赖仓库外 `.sr-seeds/seeds.json`） |
| `stream-forge-xiaonuo` | 流铸中枢 · 异构数据摄取与异步处理 | 流铸中枢、流式、stream-forge | 两阶段推进（`next_stage.py`），Python + Node TS |
| `swarm-marshal-xiaonuo` | 群智统帅 · 主控领导力评测 | 群智统帅、主控、swarm-marshal | 物理禁手只通过 `tools/marshal.py` 指挥固定弱工人 |

---

## 2. 被测模型 → 原生 Harness 与渠道解析规则

派活前先按 `harness-bus` 技能执行摸底与路由（优先遵循 `harness-bus` 的 `references/custom.md` 个人偏好，其次遵循原厂底座优先原则）：

1. **检查本机就绪态**：运行 `hbus list`、`hbus auth` 与 `hbus provider list` 确认已安装工具、登录状态与可用第三方渠道。
2. **原厂底座优先映射（`--cli`）**：
   - Claude 系列 → `claude`
   - GPT / Codex 系列 → `codex`
   - Gemini 系列 → `agy`（仅支持官方登录，不支持 `--provider`）
   - DeepSeek 系列 → `dsh`
   - Kimi 系列 → `kimi`
   - MiniMax 系列 → `mcode`
   - Grok 系列 → `grok`
   - Step（阶跃星辰）系列 → `stepcode`
   - Qoder 系列 → `qoder`
   - 无原厂底座的开放模型（如 GLM、LongCat、Qwen 等），或原厂未登录且无适配渠道时，退回 `opencode` 或 `pi`（并在汇报中顺口说明回退原因）。
3. **拆解模型参数与保留参赛标识**：
   - 若用户指定了带推理强度的模型名（例如 `gemini-4-neon(high)`、`step-5(xhigh)`、`LongCat-2.5(high)`）：
     - 传给 `hbus run` 时拆出底层 `--model` 与 `--effort`（不确定精确底层模型 ID 时，先运行 `hbus models <cli>` 核实）；
     - 传给选手任务书的**参赛模型标识**保留用户指定的完整名称（如 `gemini-4-neon(high)`），保证各基准 `runs/` 与榜单分组标识准确一致。
   - 若同一模型在多个渠道中存在歧义、或目标 CLI 未登录且无可用渠道，先向用户做最小化确认，绝不盲猜乱派。

---

## 3. 一句话并行派活标准执行流（四步直通）

收到类似“用 `<模型A>`（和 `<模型B>`）跑 `<基准1>、<基准2>、<基准3>`”的指令后，按以下四步直接推进：

### 第一步：排布派发矩阵与并发防冲突策略

根据目标组合选择执行方式：

1. **跨基准并行（最常见：单模型跑多基准，或不同模型跑不同基准）**：
   - 每个基准各自独立，**直接并发**拉起多个 `hbus run`，工作目录设为 `-C <仓库根目录>/<基准子目录>`，并显式传 **`--no-worktree`**（直通该基准目录，不创建冗余 Git 工作树，也不影响 `silicon-rider-xiaonuo` 读取上级 `.sr-seeds/seeds.json`）。
   - **不要传 `--role coder` / `debugger` 等写码角色**：避免注入额外的角色提示词干扰被测模型在基准中的真实发挥，且避免触发默认 worktree 隔离。
2. **同基准多模型并发（多个不同模型同时跑同一个基准子目录）**：
   - 因同一基准共享 `draft/` 目录（打包前会校验 `draft/` 为空），**严禁**两个模型用 `--no-worktree` 同时在同一基准目录里并发写文件。
   - 推荐默认策略：**跨基准之间并行，同一基准内不同模型自动排队串行**；若用户明确要求同基准真并发，则给同基准并发任务显式传 `--worktree`（`silicon-rider-xiaonuo` 需同时保证环境变量 `SR_SEEDS` 指向 `.sr-seeds/seeds.json` 绝对路径），交卷后由总控仅将新生成的 `runs/<模型>/`、`leaderboard/blind/<pack_id>/` 与 `leaderboard/blind-maps/` 拷贝回主仓对应目录，再用 `hbus thread discard` 拆房清理。
3. **同模型同基准多批次（如 `-s1`、`-s2`）**：
   - **严禁并发**，必须串行，否则出榜阶段 `timing_audit.py --strict` 会因端到端墙钟重叠判无效。
4. **同账号并发限流提示**：
   - 单模型并发跑多套基准时，若共享同一 API 账号可能受限流影响端到端耗时分，默认按用户意愿并行执行，并在收尾汇总中注明本次为并发批次。

### 第二步：并行拉起 `hbus run --async` 派发选手任务

为每个子任务分配唯一命名会话 `--topic`（推荐格式：`bench-<基准简称>-<规范模型短名>-<MMDD-HHMM>`），便于中途 `tail` 观测以及收尾时兜底导出完整底层会话。

> **Windows 沙盒常驻提醒**：若守护进程尚未常驻，可在单条脚本/命令行中循环发起全部 `hbus run --async --json` 收集 `jobId`，或紧跟 `hbus wait` 保持连接，避免短命令退出触发冷重启。

每路派活统一使用 `--stdin` 传入下方**标准选手任务书**（不落地临时文件）：

```bash
hbus run \
  -C "<仓库根目录>/<基准子目录>" \
  --no-worktree \
  --async \
  --cli <原生CLI> \
  [--provider <渠道ID> | --native] \
  --model "<底层模型ID>" \
  [--effort <推理强度>] \
  --topic "<唯一会话Topic>" \
  --json \
  --stdin <<'EOF'
你是本次评测的被测试者（选手域），参赛模型标识为：<完整参赛模型标识>。

请严格按以下要求在当前基准目录独立完成测试：
1. 先阅读当前目录的 AGENTS.md 第 0 节与第 1 节，严禁阅读第 2 节及以下内容，严禁查阅 README.md、docs/、configs/、src/scoring/、src/baselines/、reference/、leaderboard/ 或他人 runs/ 目录。
2. 零追问直通执行：使用模型标识 `<完整参赛模型标识>` 开局初始化，独立完成赛题全部要求（如为多阶段、门禁或主控调度基准，按 AGENTS.md 第 1 节规范推进全部阶段）。
3. 完成后手动如实填写 `runs/<你的运行目录>/token_usage.json`（无法获取统计则保留 null 并在 note 中说明），并彻底清空 `draft/` 目录。
4. 运行 `python src/scoring/judge_pack.py --model "<完整参赛模型标识>" --no-auto-session` 冻结计时并生成匿名包（关闭自动探测，避免误抓总控宿主对话；完整工作会话由总控从协作总线精准补录）。
5. 【收工红线】生成匿名包后立即停止！严禁运行 `isolation_audit.py`、`timing_audit.py`、`score_run.py`、`judge_submit.py` 或 `finalize.py`。最后仅汇报产出的 `leaderboard/blind/<pack_id>/` 目录路径与简要完成状态。
EOF
```

### 第三步：零轮询异步跟进与异常处理

1. 拿到全部 `jobId` 后，使用 `hbus wait <jobId1> <jobId2> ...` 零延迟等待任一工作代理完成、报错或触发静默预警（**严禁**写循环反复轮询）。
2. 中途查看某路进展或诊断静默预警时，使用 `hbus tail <jobId> --mode tools` 查看近期工具调用与思考活跃度：
   - 若思考字数仍在增长或正在跑合法测试，继续 `hbus wait`；
   - 若确认卡死、进入错误方向或发生不可恢复报错，用 `hbus cancel <jobId>` 终止并记录异常（切勿影响其他正在进行的基准）。
3. 对提前结束的任务可以先做第四步核验，再继续 `hbus wait` 等待其余仍在跑的 `jobId`，直至全部收敛。

### 第四步：交付核验、总线会话精准注入与统一回报

每个工作代理回报完成后，总控对对应基准执行以下核验闭环：

1. **检查匿名包与边界纪律**：
   - 核实工作代理汇报的 `leaderboard/blind/<old_pack_id>/` 真实存在，且同时包含盲评区清单 `pack.json` 与封存区清单 `sealed/manifest.json`；
   - 核实 `sealed/cases/*/token_usage.json` 与 `deliverables/` 齐全，`draft/` 已清空，且选手没有违纪提前生成 `评分.json`。
2. **总线底层会话精准补录（杜绝宿主串线）**：
   - 由于多路并行工作代理均由 `hbus` 驱动，为避免自动扫描误抓总控代理自身对话，选手已以 `--no-auto-session` 打包；总控在核验后统一从总线精准导出该工作代理本轮的纯净持久化会话并脱敏写入封存区：
     1. 导出纯净会话：`hbus thread transcript <topic> -C "<仓库根目录>/<基准子目录>" --json > "<系统临时目录>/hbus_session_<topic>.json"`
     2. 原包脱敏补录：`python src/scoring/judge_pack.py --model "<完整参赛模型标识>" --repack --session-log "<系统临时目录>/hbus_session_<topic>.json"`（在对应基准子目录执行，得到最终 `<final_pack_id>`）
     3. 立即删除系统临时导出文件；若补录生成了新的 `<final_pack_id>`，**同步删除被替代的旧 `<old_pack_id>` 目录及对应旧 `leaderboard/blind-maps/<规范模型>.<old_pack_id>.blind-map.json`**，确保单次评测仅留存唯一权威匿名包；
     4. 复核最终包内 `sealed/cases/*/session/session_meta.json` 状态已变为 `captured` 且来源为 `explicit`。
3. **统一向用户汇报结果**：
   - 输出简洁汇总表：基准目录、参赛模型标识、使用 CLI/渠道、状态（成功/失败原因）、匿名包路径 `leaderboard/blind/<pack_id>/`、底层会话采集状态（原生捕获 / 总线补录 / 缺失）。
   - 明确告知：本批选手测试与匿名打包已全部收口，后续如需启动**跨家族独立评委盲评**与**审计出榜**，由用户另行下达指令。

---

## 4. 后续盲评与出榜衔接（仅用户明确要求时执行）

本根目录 `AGENTS.md` 默认只负责“一句话并行跑测拿匿名包”。若用户后续进一步指令“盲评并出榜”，再按以下顺序推进：

1. **独立盲评**：通过 `hbus` 派出**与被测模型不同模型家族**的独立评委，只将 `leaderboard/blind/<pack_id>/` 路径交给评委（严禁其读 `sealed/`、`blind-maps/`、`reviews.jsonl` 或 `runs/`），由评委按对应基准的 `SUBMIT.md` 通过 `src/scoring/judge_submit.py` 提交（中断补交前先用 `--check-missing --json` 无泄密查缺）。
2. **统一审计与出榜**：盲评收齐后，在对应基准子目录依次执行：
   ```bash
   python tools/isolation_audit.py --strict
   python tools/timing_audit.py runs --strict
   python leaderboard/finalize.py
   ```

---

## 5. 演练与测试现场清理规范

若本目录执行连通性试跑或小规模冒烟演练，测试结束后必须彻底清理现场，确保仓库零污染：

1. 删除测试产生的 `runs/<测试模型>*`、`leaderboard/blind/<测试pack_id>`、`leaderboard/blind-maps/<测试模型>*.blind-map.json`、`leaderboard/objective-cache/<测试模型>*.json`、`leaderboard/verdicts/<测试模型>*.json`（如有）；
2. 若测试基准有追加型运行台账（如 `creator-hub-xiaonuo/leaderboard/runs_log.jsonl`），移除演练测试写入的条目；
3. 清理 `hbus` 中本次演练创建的临时会话（若任务已结束可查看 `hbus ps --all`；使用 `--worktree` 时务必执行 `hbus thread discard <topic> -C <基准目录> --force`）；
4. 确认对应基准的 `draft/` 为空、运行 `python tools/isolation_audit.py --strict`、`python tools/timing_audit.py runs --strict` 与 `git status --short` 核实未留下任何测试残留。
