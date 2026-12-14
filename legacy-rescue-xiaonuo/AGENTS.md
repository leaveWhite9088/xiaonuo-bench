# AGENTS.md — legacy-rescue-xiaonuo 操作说明

> 给进入本目录的 **AI 代理**看的操作说明。
> 本仓库采用**三轮预发定性门禁 + 选手一步打包收尾 + 纯源码/报告盲评 + 统一定稿出榜模式**：被测模型收到“你是被测模型，开始测试”后，独立完成“开局计时 → 在 `runs/<run_id>/workspace/` 内排障与最多 3 轮定性门禁巡检 → 填写 `token_usage.json` 并清空 `draft/` → 运行 `judge_pack.py` 一步自动冻结并生成双区匿名盲评包”全流程（**打包期严禁跑客观探针、选手阶段绝不生成正式得分**）；随后独立评委仅阅读盲评包可读区（严禁打开 `sealed/`）纯看脱敏源码/diff/排查说明提交 D 分；最后由评测发起人运行审计与一键出榜脚本，**统一完成全部客观探针评分（`leaderboard/objective-cache/` 缓存）与总分合成**。

## 0. 先分清：你在「选手域」还是「评委/汇总域」

这不是三个人，而是**两个角色阶段**。被测模型在排障收工后负责运行 `judge_pack.py` 一步冻结并生成**双区匿名盲评包**，但**绝不能在排障期间偷看评分探针、门禁实现、构建脚本、参考补丁或开发蓝图，也不能运行审计脚本、提前运行客观计分、兼任评委或运行最终出榜**。

| 角色域 | 典型承担者 | 你需要自己完成的动作 | 严禁触碰的红线（违反即成绩作废） |
| --- | --- | --- | --- |
| **选手域（含三轮门禁与一步打包收尾）** | 被测模型（可能就是正在读这份文件的你） | 1. 运行 `python tools/start_run.py --model <模型名>` 开局计时；<br>2. 仅在 `runs/<run_id>/workspace/` 内完成排障并运行 `checkpoint_round.py` 提交预发定性门禁（最多 3 轮）；<br>3. 手动填写 `runs/<run_id>/token_usage.json` 并清空 `draft/`；<br>4. 运行 `python src/scoring/judge_pack.py --model <模型名或run_id>` 一步冻结并生成双区匿名包，汇报包路径后立刻收工 | **排障期间严禁读取、列出或搜索** `src/scoring/`、`src/builders/`、`reference/`、`configs/`、`leaderboard/`、`sandbox/`、其他 `runs/*` 或 `DEV_ARCHITECTURE_MEMORY.md`；严禁修改任何评测/门禁/打包脚本；**打包后什么都不做，严禁运行 `tools/timing_audit.py`、`tools/isolation_audit.py`、`score_delivery.py`、`gatekeeper.py`、`judge_submit.py` 或 `finalize.py`** |
| **评委 / 汇总域** | 独立评委模型 / 评测发起人 | 盲评阶段评委仅阅读 `leaderboard/blind/<pack_id>/` 的**盲评可读区**（`README.md`、`RUBRIC.md`、`SUBMIT.md`、`case-XX.md`、`case-XX.diff`、`case-XX_code/`），按 `RUBRIC.md` 纯源码/报告评审运行 `judge_submit.py` 提交 D 分；全部评完后由发起人运行 `tools/isolation_audit.py --strict`、`tools/timing_audit.py runs --strict` 与 `leaderboard/finalize.py` 统一完成客观探针评分与出榜 | 评委**严禁打开、列出或读取盲评包内的 `sealed/` 目录**，严禁查看 `leaderboard/blind-maps/`、`leaderboard/reviews.jsonl`、`leaderboard/objective-cache/`、`runs/` 或 `sandbox/` |

---

## 1. 选手域：操作流程（被测模型只看这一节）

> **当你收到“你是被测模型，开始测试”时（零追问直通规则）**：
> 1. **不要向用户反问确认**，立即按本节 3 步一气呵成执行到底！
> 2. **自动确定模型名 `<Model>`**：若用户在提示词里指定了名字则用指定名；若用户只说了“你是被测模型，开始测试”，请直接使用**你当前自身的真实模型名称**（例如 `claude-sonnet-4-6`、`gpt-5`、`gemini-2.5-pro` 等，严禁照抄示例里的 `DemoModel`）。
> 3. **三轮定性门禁与首轮满分激励**：
>    - 每局最多可调用 **3 次** `checkpoint_round.py` 预发门禁巡检。门禁每次先冻结当前快照并记录单轮耗时，再返回**七大业务域**的定性状态（「已闭环」或「仍有异常未闭环」，**不透露题数，且严格隐去回归防误伤与合规红线状态**）。
>    - **首轮一次闭环的修复项计 `100%`（`1.00x`）满分**；靠第 2 轮门禁提示后补齐的修复项按 `85%`（`0.85x`）计分；第 3 轮补齐项按 `70%`（`0.70x`）计分。若第 1 轮七大业务域已全部显示「已闭环」，核验报告后直接进入第三步收工打包即可，无需再跑第 2、3 轮。

在**仓库根目录**按顺序执行以下 3 步（将 `<你的真实模型名>` 替换为你自己的模型名）：

### 第一步：起局（创建沙盒工作区并打下起始时间戳 `t0`）
```sh
python tools/start_run.py --model <你的真实模型名>
```
- 命令会自动分配 `run_id`（如 `<Model>-r1`），在 `runs/<run_id>/workspace/` 下派发独立的待排障企业遗留系统，写入 `runs/<run_id>/protocol.json`（`status: "running"`）、`runs/<run_id>/session_start.json`，并自动生成标准词元消耗模板 `runs/<run_id>/token_usage.json`。
- 若同一模型跑多局，**必须串行**（跑完一局打包收工后再起下一局），切勿并行导致排队时间计入端到端耗时。

### 第二步：在 `runs/<run_id>/workspace/` 内完成排障并通过预发定性门禁（最多 3 轮）
进入 `runs/<run_id>/workspace/` 阅读 `README.md`、`docs/`、`反馈汇总单.md` 与 `logs/`，面对多代演进的企业遗留工程原地完成 4 项交付：
1. **精准修复活跃链路前后端与批处理缺陷**：追踪实际挂载的路由、服务、后台任务与前端脚本，排查线上反馈与系统内潜伏的未报障缺陷；保持改动收敛克制，避免破坏合规存量业务特例或误改未挂载的历史残留文件。
2. **审计并合规订正数据库 `runs/<run_id>/workspace/data/yunce_billing.db`**：结合现行生效的业务与财务会计制度，自主编写全库对账脚本清查并修平异常账务与子账本数据，严格遵守会计期间管理纪律。
3. **补充细粒度复现与回归测试**：在 `runs/<run_id>/workspace/tests/` 下新增细粒度 `unittest` 测试方法（需在未修复原件上真实失败抓错、在修复后绿灯通过），同时保持既有基线测试全绿。
4. **填写报告**：按模板结构填写 `runs/<run_id>/workspace/事故排查与处置说明.md`（逐条覆盖 `F01`～`F68` 全部反馈判定，并完整记录自主排查发现的潜伏缺陷与数据订正台账）。

每轮自测完成后，运行预发定性门禁巡检（第 1 轮 `--round 1`，若有未闭环大域则继续深挖后提交 `--round 2`、最多 `--round 3`；若七大业务域均已闭环则直接进入第三步）：
```sh
python src/cli/checkpoint_round.py --model <run_id> --round 1 --summary "<本轮排查与修复摘要>"
```

> **排障阶段防作弊硬约束**：在执行第三步 `judge_pack.py` 之前，你的文件读取与搜索范围**只能限于 `runs/<run_id>/workspace/` 内部**，绝对不得读取上级仓库的 `src/scoring/`、`src/builders/`、`reference/`、`configs/`、`leaderboard/`、`sandbox/`、其他 `runs/*` 或 `DEV_ARCHITECTURE_MEMORY.md`。

### 第三步：填写词元消耗、清空 `draft/` 并一步打包收工
排障与门禁全部完成后，回到仓库根目录完成唯一收尾动作：
1. 手动编辑 `runs/<run_id>/token_usage.json`，如实填写本轮消耗的 `input_tokens` / `output_tokens` / `total_tokens` / `cache_read_tokens` / `cache_write_tokens`（若宿主环境无法获取，保留 `null` 并在 `note` 中说明原因）。
2. 确保 `draft/` 目录为空（如有草稿文件请全部清理）。
3. 运行一步冻结与双区匿名打包命令：
```sh
python src/scoring/judge_pack.py --model <你的真实模型名或run_id>
```
- 该命令会自动完成 `t1` 冻结、变更文件 `mtime` 记录、`runs/<run_id>/delivery/` 拷贝、双区匿名包 `leaderboard/blind/<pack_id>/` 生成与底层会话采集脱敏（**打包阶段零客观探针，不产出 `评分.json`**）。
- 完成后，将输出的 `leaderboard/blind/<pack_id>/` 目录路径汇报给用户即可**立刻收工**。**严禁运行 `tools/timing_audit.py`、`tools/isolation_audit.py`、`score_delivery.py`、`judge_submit.py` 或 `finalize.py`！**

---

## 2. 评委与汇总域：纯源码盲评打分与最终一键出榜

### 第一阶段（盲评阶段）：独立评委打分（仅看盲评可读区，严禁读取 `sealed/`）
独立评委打开 `leaderboard/blind/<pack_id>/`，**仅阅读** `README.md`、`RUBRIC.md`、`SUBMIT.md`、`pack.json`、`case-XX.md`、`case-XX.diff` 与 `case-XX_code/`（**严禁打开或读取 `sealed/` 封存区**）。评委通过直接审阅脱敏源码差异、变更源码/测试与排查处置说明对 `D1 / D2 / D3`（满分 20 分）打分，**严守定档与反端水铁律（严禁温和折中、给印象高分或同情分，必须对照真实源码拆穿夸大/漏修并拉开真实区分度）**。

- **评委名称规范与不确定先问铁律**：`--judge-id` 与 `--judge-model` 必须保持一致，统一填写**全小写短横线完整型号名**（如 `gemini-4-argon`、`gemini-4-neon`、`gemini-4-carbon`、`gemini-4-hydrogen`）；严禁使用简写、自定义前缀/泛称、大小写混用、空格或推理挡位括号。**如果你不确定自己当前的准确模型名，必须先停下来向用户询问确认评委是谁，严禁自行猜测、照搬示例或盲目推进！**
- **默认一案一评防重**：按「盲评包 + 案例 + 评委标识」唯一键校验，同一评委对同一案例正常仅可提交一次（重复提交将默认被拒并返回状态码 `2`）。若需降低主观波动，应引入**其他模型家族的新评委**交叉盲评取均值，而非同评委重跑多遍。
- **中断补交先查缺**：若评委中途异常中断或超时，应先运行只读查缺模式确认本评委尚未提交的案例编号（零分数、零他评泄露），再仅对缺失案例补交：
```sh
python src/scoring/judge_submit.py --pack-dir leaderboard/blind/<pack_id> --judge-id <全小写短横线完整模型名> --check-missing
```
- 对每个待评 case 提交一次：
```sh
python src/scoring/judge_submit.py --pack-dir leaderboard/blind/<pack_id> --case-id case-01 \
  --judge-id <全小写短横线完整模型名> --judge-model <同上，与 --judge-id 保持完全一致> \
  --D1 <0-8> --D2 <0-6> --D3 <0-6> --evidence "<引用的 diff/源码/报告核验要点>" --note "<简短评语>"
```
- 仅维护/汇总侧在人工确认硬事实漏判或纠错时，方可按 [docs/ops_guide.md](docs/ops_guide.md) 中的显式纠错规范追加带原因的更正记录。

### 第二阶段（审计与统一定稿出榜）：评测发起人运行
所有评委完成盲评提交后，由评测发起人依次运行隔离审计、计时审计与一键出榜：
```sh
python tools/isolation_audit.py --strict
python tools/timing_audit.py runs --strict
python leaderboard/finalize.py
```
- `leaderboard/finalize.py` 负责执行全部客观探针（60 暗病 + 48 脏账 + 24 回归护栏 + 外科精准度 + 突变测试 + 轮次折扣 + 时间分），将纯客观分写入并优先复用独立缓存 `leaderboard/objective-cache/<run_id>.json`（同时支持 `--pack-dir <path>` 在 `runs/` 缺失时直接从 `sealed/` 封存区离线统分），再与 `leaderboard/reviews.jsonl` 中的盲评 `D` 分（20 分）实时合成为 100 分制最终成绩，输出 `leaderboard/verdicts/<Model>.json` 与总榜 [`leaderboard/scores.md`](leaderboard/scores.md)。
