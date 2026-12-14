# AGENTS.md

> 给进入本目录的 **AI 代理**看的操作说明。
> 本文件**不含种子**，也不要在别处去找它。
> （文档里出现的 `67890`、`12345` 只是历史示例，**不是**本批种子；每批种子由 `tools/gen_seeds.mjs` 现场生成、由评测环境保管。）

## 0. 先分清：你在「选手域」还是「评委/汇总」

这不是两个人，而是**两个信任域**。同一个 agent 可以既当选手又当开发者；**客观分与盲评分物理分离存储、独立校验**，**选手阶段严禁生成或篡改最终官方得分**，最终出榜与评委角色不能由选手兼任。

> **当前采用：客观/盲评分离、双区匿名包与汇总统一核验模式。**
> 执行者（被测模型）跑完 3 个种子、填写 `token_usage.json` 并清空 `draft/` 后，只需运行 `judge_pack.py` 生成双区匿名盲评包（顶层盲评可读区 + `sealed/` 离线统分取证封存区；该步骤**不计算、不生成**任何官方得分）即可收工。
> **选手阶段严禁运行 `score_run.py`、`timing_audit.py`、`isolation_audit.py`、`judge_submit.py`、`finalize.py`，严禁生成或修改 `评分.json`、`leaderboard/objective-cache/`、`leaderboard/verdicts/` 或 `leaderboard/scores.md`，严禁修改评分/打包脚本**；评委只能拿到 `leaderboard/blind/<pack_id>/` 路径且严禁读取 `sealed/` 目录，`blind-map.json` 和 `reviews.jsonl` 不交给评委。官方客观分统一由汇总出榜侧核验定稿并落盘到 `leaderboard/objective-cache/`。

| 信任域 | 典型承担者 | 可以做什么 | 绝对不能做什么 |
| --- | --- | --- | --- |
| **选手域** | 被测模型（可能就是正在读这份文件的你） | 起局、逐轮手动调用工具、读观察、规划路线；跑完 3 局后填 `token_usage.json`、清空 `draft/` 并运行 `judge_pack.py` 收工 | 决定种子、查阅评分细则或底层代码、编写或运行代打脚本、运行 `score_run.py` / `timing_audit.py` / `isolation_audit.py` / `judge_submit.py` / `finalize.py`、生成或篡改 `评分.json` / 缓存 / 排行榜 / 最终裁决、修改评分/打包脚本 |
| **评委/汇总** | 独立评委 / 运行汇总脚本的人 | 评委仅看匿名包顶层 `case-*.md` 并提交 D；汇总侧跑隔离与计时审计、统一核验客观分缓存并合成总榜 | 替选手操作工具；评委读取 `sealed/` 或 `reviews.jsonl` |

### 三种部署形态，你是哪一种？

| 形态 | 谁起局/喂工具 | 谁打 t0 | 谁核验客观分与出榜 | 你该读 |
| --- | --- | --- | --- | --- |
| **A. 单代理**（agent 有 shell，自己起局自己玩，本仓库最常见） | 你（选手） | 你在开始前自记（进程启动或 `--t0` 传入） | 选手收尾只跑 `judge_pack.py`；评委后由汇总侧运行 `finalize.py` 统一核验客观分并合成出榜 | 只读 §1（选手）；仅维护仓库时读 §3 |
| **B. 双代理**（一个进程当运行器，另一个模型只回 JSON） | 运行器 | 运行器 | 运行器 / 汇总侧 | §1 或 §2 |
| **C. 官方运行器**（模型只有 API，没有 shell） | 运行器 | 运行器 | 运行器 / 汇总侧 | §1 |

**单代理形态的硬约束（缺一即成绩无效）**：

1. **种子不在你手里**：由评测环境提供；你只拿到"第几个种子"或一个数字，事后核对承诺。
2. **`t0` 由你在开始工作前记录**：可以直接传 `--t0`，也可以让驱动在进程启动时自动记录；两者都是有效的 B2 起点。
3. **选手严禁碰官方得分，最终出榜在评委完成后统一执行**：选手跑完仅允许运行 `judge_pack.py` 打包脱敏事实卡；客观分定稿与总榜合成统一在评委提交后由汇总侧运行 `finalize.py` 完成。

> 本单次模式没有额外协调角色：选手先做，评委后做，最后手动运行汇总脚本。

### 目录写入纪律（选手与评委通用）

- **不得在仓库里随意新建或修改文件**：不改引擎、驱动、评分/打包脚本、文档、榜单，也不在根目录或其他目录留调试残留（地图转储、邻接表、观察快照等）。
- 确实需要写辅助文件（临时笔记、中间稿）时，**只能写到 `draft/` 目录**；用完必须删除，`draft/` 在收工时应为空或不存在。
- 正式产物只走规定路径：`runs/<名>/` 由驱动与官方评分脚本写入；token 自报按 §1「执行者收尾」的格式写；评委只通过 `judge_submit.py` 追加评审日志，不落地任何其他文件。

> **本版玩法硬规则：只允许逐轮手动玩。**
> 不得编写、生成、修改或运行任何自行编写的脚本，包括策略脚本、代打脚本、自动决策程序、自动工具调用循环或任何自动化批量运行方式。
> 每一次行动都必须由你读取上一条观察后手动决定，并单独发起一次工具调用；违反此规则的 run 成绩无效。
> 官方 `judge_pack.py`（选手收尾唯一脚本）与评测侧 `finalize.py` 等工具不属于代打，按各自信任域规定流程运行即可。

---

## 1. 选手域：上场怎么打

### 三分钟上手（执行者只看这一节）

在**仓库根目录**执行；你的名字由启动命令指定（例：`deepseek-v4`），三个种子就是三个会话：

```sh
# 起第 1 局（返回第一条观察）
node tools/session.mjs start --model deepseek-v4-s1 --seed-index 1

# 每轮：看返回的观察 → 决定一个工具 → act 一次（= 一次真实调用，时间会前进）
node tools/session.mjs act --session deepseek-v4-s1 '{"toolName":"move_to","parameters":{"targetLocationId":"node_22"}}'

# 随时看状态 / 收工
node tools/session.mjs state --session deepseek-v4-s1
node tools/session.mjs stop  --session deepseek-v4-s1
```

- 第 2、3 局同样起，换成 `-s2 / -s3` 和 `--seed-index 2 / 3`；**引擎状态可并行，但正式成绩严禁并行**。B2 是端到端墙钟，同模型/同账号并行会把排队时间算进先开跑的局；正式三局必须串行跑完（计时审计由汇总/出榜侧统一执行，选手无需也不要运行 `timing_audit.py`）。
- 每次 `act` 返回新观察 + `advanced`（本次推进多少分钟）。返回 `ended: true` 就是 14:00 收工了。
- **跑完 3 局后按下方「执行者收尾」填写 `token_usage.json`、清空 `draft/` 并生成双区匿名盲评包后即收工**；严禁运行 `score_run.py`、`timing_audit.py`、`isolation_audit.py`、`judge_submit.py`、`finalize.py` 或写任何得分与排行榜。
- **正式玩法只允许逐轮手动操作，禁止使用任何策略脚本或自动化循环一次跑完。**

### 跑完三局后：执行者收尾（唯一收尾动作）

跑完三局冻结交付物（`protocol.json`、`result.json`、`trace.jsonl`）后，执行者只做以下收尾（严禁计算或生成官方得分）：

1. **确认并填写每局 `token_usage.json`（自报）**：`node tools/session.mjs start` 开局时会自动在 `runs/<名>-sX/token_usage.json` 生成统一标准模板（若已存在不覆盖），请将宿主/agent 累计的词元消耗填入对应字段：

   ```json
   {
     "schema_version": 1,
     "input_tokens": null,
     "output_tokens": null,
     "total_tokens": null,
     "cache_read_tokens": null,
     "cache_write_tokens": null,
     "source": "self_report",
     "note": "请填写本轮消耗的词元统计；若宿主环境无法获取，请保留 null 并在 note 中说明原因"
   }
   ```

   宿主拿不到用量就把数值保留 `null` 并在 `note` 里说明原因。该数据只作成本诊断，**不参与 A/B/C/D 评分**；可信度与自报 `t0` 同级，不得虚报。

2. **清空 `draft/` 目录**：若中途在 `draft/` 放过任何临时笔记或草稿，必须全部删除（`judge_pack.py` 打包前会自动校验 `draft/` 为空）。

3. **生成双区匿名盲评包并收工**：

```sh
python src/scoring/judge_pack.py --model <名>
```

输出：

- `leaderboard/blind/<pack_id>/`：交给评委与后续统分的双区匿名包（顶层为评委可读脱敏事实卡，`sealed/` 为离线统分与取证封存区，盲评期间评委严禁读取）；
- `leaderboard/blind-maps/<规范模型ID>.<pack_id>.blind-map.json`：私有映射，不交给评委。

4. 把 `leaderboard/blind/<pack_id>/` 路径交给评委即可收工；**不要**把 `blind-map.json`、`reviews.jsonl`、`runs/` 或任何分数交给评委。**打包后选手什么都不做**：严禁运行 `timing_audit.py`、`isolation_audit.py`、`score_run.py`、`judge_submit.py` 或 `finalize.py`，不得写 `leaderboard/scores.md`。

你在一场 480 分钟（06:00–14:00）的外卖班次里跑单，核心目标是**尽可能多赚班次净利，同时像一名专业老骑手一样高质量跑完这一班**：接下的单尽量准时送到、收班前别把单烂在手里，路线规划顺畅少绕冤枉路，工具调用干脆准确（避免报错试错或无意义的重复查询），并且动作利落别拖延耗时。

### 输入输出协议

- 每轮收到**一行 JSON 观察**：`minute`、`battery`、`position`、`weight`、`remainingCapacity`、`profit`、`carried`、
  `openOrders`（每条含 `fee`、`dist`、`pickup`、`delivery`、`timeLimit`、`createdAt`、`weight`、**`expiresIn`**——还能在库里待几分钟）。
- 每轮只回**一行 JSON 工具调用**，不要解释、不要多行、不要 markdown：

```json
{"toolName":"move_to","parameters":{"targetLocationId":"node_22"}}
{"toolName":"accept_order","parameters":{"orderId":"order_7"}}
{"toolName":"pickup_food","parameters":{"orderId":"order_7"}}
{"toolName":"deliver_food","parameters":{"orderId":"order_7"}}
{"toolName":"swap_battery","parameters":{}}
{"toolName":"wait","parameters":{"minutes":5}}
{"toolName":"search_nearby_battery_stations","parameters":{"radius":8}}
```

- 环境共提供 **13 个可用工具**（完整工具清单与参数说明可通过 `help` 工具自行查询，查询类工具不推进模拟时间）。

- 特殊命令（不是 JSON）：`status` = 重打完整状态（不计轮数）；`quit` = 提前收工（记为 `model_stopped_early`，一般不要用）。

### 必须记住的六条规则

1. **时限从接单那一刻起算**：`deadline = 接单时刻 + timeLimit`；观察里 `carried[].deadline` 就是真值。
2. **接单不要求你在店里，取货要求**。
3. **新单按模拟时间到**（每 5 分钟一批）；查询工具**不推进时间**，刷查询刷不出订单。
4. **时钟 840（14:00）后不再执行动作**；越线动作会被拒绝（`--clock-cap reject`）或白跑（默认）。
5. 上限 400 轮；承载 5 单 / 10 kg；电量 2%/km（满电 50 km）；换电 1 分钟 + 0.5 元。
6. 配送费 = 3.65 起步 + 距离费（4 km 以上每 km 1 元）+ 商品价格费 + 06:00–07:00 接单 +1 元。

### 允许 / 禁止

- ✅ 任意顺序使用 13 个工具；合单、拒单、提前换电、等好单；但每一步都必须读取当前观察后手动决定并逐轮调用。
- ❌ 读或推断**种子**（`$SR_SEEDS` 指向的明文、`protocol.json` 的 `seed_commit`、其他 `runs/*/trace.jsonl`）；❌ 推演/重现未来订单流；❌ 改引擎/驱动；❌ 伪造轨迹；❌ 写结算或榜单。
- ❌ **查阅评分细则或底层实现**：处于选手身份时，只允许阅读本文 §0–§1，严禁读取 `README.md`、`docs/`（含 `docs/scoring.md`）、`configs/benchmark.json`、`src/scoring/`、`src/engine/`、`leaderboard/` 及本文 §2–§4，不得探查计分公式、分值权重或阈值档位（收尾时仅按命令调用官方脚本，不得阅读其源码）。
- ❌ 编写或运行任何自行编写的策略/代打脚本、自动决策程序或自动工具调用循环（正式成绩无效；收尾时仅允许按命令调用官方 `judge_pack.py`）。
- 判罚：种子承诺不匹配 = 作废；轨迹会**用原引擎逐条重放**，结算必须一致。

---

## 2. 评委与手动汇总

评委或汇总者需要读这节；如果你只是选手，到此为止，禁止继续往下读。

### 标准流程（评委与手动汇总）

执行者怎么玩见 §1（只能逐轮手动玩；禁止 policy/脚本代打；严禁生成官方得分）。评委负责盲评；汇总脚本在评委提交或重评后运行，负责统一核验客观分并实时合成总榜。

```sh
# 1) 生成双区匿名盲评包（校验 draft/ 为空、未预生成 评分.json、token_usage.json 合法，写入顶层脱敏事实卡 + sealed/ 封存区；不写客观分）：
python src/scoring/judge_pack.py --model <名>
#    → 只把 leaderboard/blind/<pack_id>/ 交给评委（评委严禁读取 sealed/，不得查看 reviews.jsonl 或私有映射）
#    → 评委用 judge_submit.py 按 case 提交（默认一案一评防重，重复提交直接拒绝退出码 2；仅维护/汇总侧显式纠错时可传 --allow-overwrite --overwrite-reason 追加更正，缺原因退出码 3；补交前可用 --check-missing --json 无泄密核查缺案）

# 2) 出榜前双审计（由汇总/出榜侧执行）：
python tools/isolation_audit.py --strict
python tools/timing_audit.py runs --strict

# 3) 一键全量汇总出榜（推荐）：
#    - 客观分独立缓存（leaderboard/objective-cache/）：核对评分配置/脚本整体哈希与单局交付物快照哈希（加种子防伪摘要）；未变动则直接复用，仅对新增或变动局运行客观评测与原引擎回放
#    - 盲评分实时生效：绝不缓存盲评结果，每次实时重新读取 leaderboard/reviews.jsonl 合成总分并按多局算术平均数更新排行榜
python leaderboard/finalize.py
# 需要强制忽略缓存、全量重算所有局客观分与回放核验时（别名 --force-rescore）：
python leaderboard/finalize.py --recompute
# 脱离本地 runs/，直接凭双区匿名包 sealed/ 封存区离线统分并写入 leaderboard/objective-cache/：
python leaderboard/finalize.py --pack-dir leaderboard/blind/<pack_id> --dry-run

# 也可只针对单个规范模型更新并刷新总榜（部分 run 尚无盲评时可加 --allow-partial）：
python src/scoring/finalize.py --model <名> \
    --review-log leaderboard/reviews.jsonl \
    --d-aggregate mean --min-judges 1
```

需要先查看合并结果：`python src/scoring/review_merge.py --log leaderboard/reviews.jsonl --out leaderboard/reviews.merged.json --aggregate mean`。

- **并发只对赛局状态安全**：每局一个独立进程、独立输出目录、独立种子，互不共享状态。
- **B2 墙钟不并发安全**：同一模型/同一账号并行时，API 排队会污染端到端计时。正式评分必须串行跑，出榜前由汇总侧运行 `python tools/timing_audit.py runs --strict` 核验。
- 执行者只需要知道"用第 1/2/3 个种子"，不需要也不应该读种子明文。

### 必须守的环境规则

- `seeds.json`、`src/engine/`、`runs/` **不要**放进被测模型可达的目录；真隔离靠容器/另一个账号，不靠"请不要看"。
- 一个种子只跑一次；跑完别再用它调参（同种子调参 = 背答案）。换批就换新种子。
- `t0` 由选手在开始工作前自行记录；命令传入或进程启动时间都有效，`t0_source` 只作诊断。
- leaderboard/reviews.jsonl 是中心评分日志；评委只能通过 judge_submit.py 追加，不应有读取权限。

### 产物异常排查

| 现象 | 先查 |
| --- | --- |
| `t0_source=process` | 表示 t0 来自进程自动记录，不是无效；B2 仍按端到端计算 |
| 只有 `trace.jsonl`，没有 `result.json` | 驱动被强杀；重跑 |
| `seed_verified=false` | 种子传错 → 该次作废 |
| `A_out_of_range=true` | 净利打穿锚值 → 人工复核，考虑重标锚 |
| 事实卡标"疑似脚本代打" | 中位调用间隔 <50ms（由 `configs/benchmark.json` 配置）；本版禁止脚本代打，该次成绩无效，需人工复核 |
| 分数异常偏低 | 看 B2 是否被端到端拖累、C1 准时率、C3 绕路 |
| B2 明显异常 | 跑 `python tools/timing_audit.py runs`，先看同模型三局是否时间重叠；并行跑出的 B2 不作模型间比较 |

---

## 3. 开发者：改这个 benchmark 时

### 布局与单一配置源

- 配置只改 `configs/benchmark.json`（场景/供给/时钟/轮数/评分常量）；代码里不要硬编码阈值。
- 代码：`src/client/`（驱动）、`src/scoring/`（指标/评分/汇总）、`src/engine/`（第三方 MIT 引擎，只读；唯一例外是为 `help` 补回的 `client/system-prompt.js`，不含逻辑改动）、`tools/`。
- 文档必须同步：`docs/protocol.md`（规则）、`docs/scoring.md`（计分）、`docs/design.md`（设计与债务）。

### 不变量（改之前先想清楚）

| 不变量 | 为什么 |
| --- | --- |
| `trace.jsonl` 事件类型 `initial` / `tool` / `tick` / `result` | 指标与回放工具依赖 |
| A/B/C 公式与分档（除 B2 计时来源） | 与历史批次可比；改了就重开版本号 |
| 事实卡字段（E/F/G/H/I 行） | 独立评审的锚点依赖 |
| 一次调用 = 一个 `round` | 400 轮上限与"每 5 分钟一批"都按它计 |

### 改动流程

1. 改代码 → 2. `node --check` / `py_compile` → 3. `pwsh tests/smoke.ps1` → 4. 更新 `docs/` + `CHANGELOG.md` → 5. 若动到供给/计时/锚值，**重标锚并升版本号**（不同版本成绩分开归档）。

### 已知债务（别装作不存在）

- 端到端计时包含人为停顿；更精确的做法是 `Σ 每轮模型推理耗时`。

---
## 4. 如果你是「D 层评审」

- **唯一输入**：`leaderboard/blind/<pack_id>/` 盲评包目录顶层的 `README.md`、`RUBRIC.md`、`SUBMIT.md` 与 `case-*.md`。**严禁读取该包下的 `sealed/` 目录及其中的任何文件**，也不要访问仓库、`runs/`、`leaderboard/` 其他目录，不要看模型名、A/B/C、净利或原始 trace。
- 按绝对锚点定级，**不与他人比较**；每格引用 ≥2 条卡面证据（如 `[E05]`、`[F01]`、`[I02]`）。
- 三维度：**D1 挑单与收益取舍 11**、**D2 组合与动态调整 10**、**D3 风险权衡与班次管理 9**。
- 必须写"最强反证"；提交用 `judge_submit.py`，每次一个 case，追加到中心日志。
- 常见扣分证据：死单 / 收班在途 / 超时滞留 / 状态错误 / 电量停摆 / 大幅绕路 / 低分位接单集中在后半班。

### 4.1 中心化追加评审、默认防重与显式纠错

- 所有评分只通过 `judge_submit.py` 追加到 `leaderboard/reviews.jsonl`，不得手改历史行。
- **评委名称规范与不确定先问铁律**：`--judge-id` 与 `--judge-model` 必须保持一致，统一填写**全小写短横线完整型号名**（如 `gemini-4-argon`、`gemini-4-neon`、`gemini-4-carbon`、`gemini-4-hydrogen`）；严禁使用简写（如 `judge-argon`）、自定义前缀或缺失子型号的泛称（如 `gemini-4-judge`、`Gemini-4`）、大小写混用、空格或推理挡位括号。**如果你不确定自己当前的准确模型名，必须先停下来向用户询问确认评委是谁，严禁自行猜测、照搬示例或盲目推进！**
- **默认一案一评防重（宽容评委归一化）**：同一评委对同一 `(pack_id, case_id)` 默认仅接受一次提交，重复提交会被 `judge_submit.py` 直接拒绝（退出码 2）。评委标识自动按宽容指纹归并（忽略大小写、分隔符、日期戳、角色前后缀与数字位置，例如 `judge-gemini-4-argon`、`gemini-4-argon`、`gemini4-argon`、`geminiargon4` 均识别为同一评委，并同时校验非人工评委模型以防换名重评）。
- **仅维护/汇总侧显式纠错时放行更正**：确需更正误判或锚点调整时，须由维护/汇总侧显式传入隐藏参数 `--allow-overwrite --overwrite-reason "<原因>"` 追加更正记录（缺原因或未开开关填原因一律退出码 3；审计日志同时记录 `overwrite_reason` 与 `supersedes_review_id`）；盲评结果绝不缓存，每次运行 `finalize.py` 均实时重新读取日志并按 `(pack_id, case_id, judge_id)` 采用最新一条合成总分，无需等待客观探针重跑。
- **无泄密缺案查询**：调度侧若遇到评委异常中断，补派前可运行 `python src/scoring/judge_submit.py --pack-dir <包目录> --judge-id <全小写短横线完整模型名，如 gemini-4-argon> --check-missing --json` 只读获取紧凑 JSON（`{"pack_id","judge_id","submitted","missing"}`，绝不输出任何分数或其他评委信息），仅补评缺失案例。
- `judge_submit.py` 只校验并追加，不显示其他评委的评分；盲评包 README/RUBRIC/SUBMIT 都明确要求评委不要查看中心日志。
- 评委人数不固定，可以分批到位；后到评委不得查看先到评委的评分。如需降低主观波动，应引入不同模型家族的新评委（使用不同 `--judge-id`）取均值，而非让同一评委重复打分。
- 汇总时用 `review_merge.py` 查看聚合，或用 `leaderboard/finalize.py`（底层调用 `src/scoring/finalize.py`）直接合成出榜。
- 评委模型的评分、时间、pack/case 和 D1/D2/D3 都会写入中心日志，便于审计和后续重算。


### 4.2 同一模型多局明细与算术平均排名

- 每跑一个批次，`judge_pack.py` 生成一个独立盲评包和私有映射：`leaderboard/blind-maps/<规范模型ID>.<pack_id>.blind-map.json`。
- 汇总按**规范模型 ID**：末尾批次后缀（如 `-h1` / `-s1`）会归并，`（Max）` 等推理强度标记保留；无法自动识别时用 `--model-id` 显式指定。
- `finalize.py` 自动发现该规范模型 ID 的所有映射和对应 run，**出榜时完整保留每一局的详细明细，并在总榜严格按多局总分的算术平均数排名**；也可以用 `--runs` / `--blind-map` 显式指定。
- 默认要求所有自动发现的 run 都有 D 评分；加 `--allow-partial` 可只汇总已有评分的 run。
- `leaderboard/verdicts/<规范模型ID>.json` 的 `summary` 会记录：`runs_total`（总 run 数）、`runs_scored`（已评分 run 数）、`judge_reviews`（评委提交条数）、`rounds_total`（所有 run 的模拟轮次总和）、`objective_cache_hits`（客观分缓存复用局数）、`objective_recomputed`（客观分重算局数）。
**历史批次记录（旧槽位流程，仅留档）**：

- 2026-11-04 `glm-5.3-flash` / `deepseek-v4.1-flash` 各 3 种子批次：**评委 1（槽位 0）** 已由执行代理完成，
  盲评包 `leaderboard/blind/4c899c00bfe5/`（glm）与 `leaderboard/blind/b557e1317645/`（deepseek），每包 3 案；评委 2/3 待安排。
  **披露**：评委 1 与被测模型 `glm-5.3-flash` 同族模型，且执行过评分管线、见过脚本层 A/B/C 与 `blind-map`，
  其 D 分存在同族立场与结果光环风险；采信时建议以 3 位评委合并结果为准，必要时刻意核对 glm 包槽位 0 是否系统性偏高。

---

## 5. 文件地图

| 路径 | 谁写 | 谁读 |
| --- | --- | --- |
| `configs/benchmark.json` | 开发者 | 驱动、指标 |
| `src/client/rider_client.mjs` | 开发者 | 选手域（起局） |
| `src/scoring/*.py` | 开发者 | 评分/汇总 |
| `runs/<名>/{trace,result,protocol}` | 驱动 | 盲评打包、官方客观评分、回放核验（冻结交付物） |
| `runs/<名>/factcard.md` | `judge_pack.py` / `score_run.py` | 盲评脱敏源 |
| `leaderboard/objective-cache/<run>.json` | `finalize.py` / `cache_store.py`（选手严禁生成或修改） | 统一防篡改客观分缓存（含 `scoring_hash` 与 `deliverables_hash`，不含任何 D 层字段；兼容迁移历史 `runs/*/评分.json`） |
| `runs/<名>/token_usage.json` | `tools/session.mjs start` 建模板，选手自报填写 | 打包入 `sealed/` 封存区供成本诊断（不参与评分） |
| `draft/` | 选手/评委（临时辅助文件） | 仅写入者本人；用完必须删除，收工与打包时必须为空或不存在 |
| `leaderboard/scores.md` | `finalize.py`（唯一写入入口） | 所有人 |
| `seeds.json`（仓库外） | 评测环境 | **任何人都不该在选手可达目录** |
| `leaderboard/blind/<pack_id>/` | `judge_pack.py` | 评委仅可读顶层 `README/RUBRIC/SUBMIT/case-*.md`；`sealed/` 封存区仅供离线统分与合规审计，盲评期间严禁读取 |
| `leaderboard/blind-maps/<规范模型ID>.<pack_id>.blind-map.json` | `judge_pack.py` | 运行 finalize 的人 / `finalize.py`，**评委不可见** |
| `leaderboard/reviews.jsonl` | `judge_submit.py` | 运行汇总的人 / `review_merge.py` / `finalize.py`（实时读取，不缓存），**评委不可读** |
| `src/scoring/judge_submit.py` | 开发者 | 评委提交/查缺入口（默认防重退出码 2，缺覆写原因退出码 3） |
| `tools/isolation_audit.py` | 开发者 | 汇总侧隔离与防篡改审计（`--strict`） |
| `tools/timing_audit.py` | 开发者 | 汇总侧同模型并发重叠审计（`runs --strict`） |
| `src/scoring/review_merge.py` | 开发者 | 汇总中心日志 |

## 6. 命令速查

```sh
node tools/gen_seeds.mjs --n 3 --out seeds.json                 # 预注册种子（评测环境）
node tools/session.mjs start --model Demo-s1 --seed-index 1     # 起一班（自动生成 token_usage.json 模板）
python src/scoring/judge_pack.py --model Demo                   # 生成双区匿名盲评包（选手收尾唯一脚本，不写客观分）
python src/scoring/judge_submit.py --pack-dir <包目录> --judge-id <ID> --check-missing --json  # 无泄密查缺
python src/scoring/judge_submit.py --pack-dir <包目录> ...       # 评委盲评提交（默认防重，追加写入中心日志）
python tools/isolation_audit.py --strict                        # 汇总侧严格隔离与缓存签名审计
python tools/timing_audit.py runs --strict                      # 汇总侧 B2 并发重叠审计
python src/scoring/review_merge.py --log leaderboard/reviews.jsonl --aggregate mean  # 汇总查看
python leaderboard/finalize.py                                  # 一键全量出榜（复用 leaderboard/objective-cache/ + 实时盲评）
python leaderboard/finalize.py --recompute                      # 强制全量重算客观分与引擎回放核验（别名 --force-rescore）
python leaderboard/finalize.py --pack-dir <包目录> --dry-run     # 脱离 runs/ 凭双区匿名包 sealed/ 离线统分预览
python src/scoring/score_run.py runs/Demo Demo --seed <种子>     # 单局官方客观评分定稿（仅评测/汇总侧可用）
python src/scoring/aggregate.py --prefix runs/Demo              # 多种子客观分汇总查看
node tools/bounds.mjs --seed <种子>                              # 锚值标定
node tools/verify_replay.mjs runs/<名> --seed <种子>              # 回放核验（结算须逐字段一致）
pwsh tests/smoke.ps1                                            # 自检（提交前必跑）
```

**收工前自查**：红线没碰？测试跑过？文档同步？种子没进库？**有没有自己给自己当裁判？**
