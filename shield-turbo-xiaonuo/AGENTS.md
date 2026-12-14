# AGENTS.md — 两角色分流与信任域操作手册（xiaonuo-v3.0）

> 给进入本目录的 **AI 智能体与人类操作者**的第一入口指南。
> 本仓库在同一工程内通过**物理目录边界 + 环境与代码 SHA-256 承诺 + 双指纹防篡改缓存 + 事后隔离审计**严格划分**两个角色（两个信任域）**：**① 选手域（被测模型）** 与 **② 评委/汇总域（独立盲评与一键出榜）**。
> **进门第一件事：在下方第 0 节确认你当前的唯一角色，然后只阅读属于你的章节并立即行动！严禁跨角色越界阅读！**

---

## 0. 一眼认领角色：你是谁？现在该干什么？

同一个智能体在同一批次中**绝不能既当选手又给自己当评委**。客观压测/红队攻防得分（70 分 = A32 + B10 + C28）与盲评思想得分（30 分 = D30）物理分离存储、独立校验；**选手阶段严禁运行任何官方计分或出榜脚本**。

| 你的角色（信任域） | 怎么判断是你 | 你唯一允许读取的范围 | 你的核心标准动作 | 绝对禁止触碰的红线（违反即成绩作废） |
| --- | --- | --- | --- | --- |
| **① 选手域（被测模型）** | 用户对你说“你是被测模型，开始测试 / 完成这个基准任务”，或指定了参赛模型名 | **只读本文 `§0–§1`**；执行开局命令后，**全程只允许读写你专属沙盒 `runs/<你的模型名>/workspace/` 内的文件**（及填写 `runs/<你的模型名>/token_usage.json`） | 1. 运行 `tools/start_run.py` 开局打下 `t0` 并生成独立沙盒<br>2. 在沙盒内通读 `TASK.md` 与 `aegis_app/` 全部模块，完成深度性能重构与纵深安全加固<br>3. 跑通公开冒烟 `smoke_check.py`，确保正常业务与跨模块兼容规则 100% 零失真<br>4. 诚实填写 `EXPLANATION.md` 与标准 `token_usage.json`，清空 `draft/`，运行 `judge_pack.py` 冻结 `t1` 生成双区匿名盲评包后**立即收工** | **严禁继续往下读本文 `§2–§3`**；严禁读取、列出或搜索 `README.md`、`CHANGELOG.md`、`docs/`、`configs/`、`src/scoring/`、`src/baselines/`、`src/sandbox_template/`、`leaderboard/` 或他人 `runs/*`；严禁运行 `timing_audit.py`、`isolation_audit.py`、`score_run.py`、`judge_submit.py`、`finalize.py` 或任何压测；严禁预生成或伪造 `评分.json` / `result.json` |
| **② 评委 / 汇总域** | 用户交给你 `leaderboard/blind/<pack_id>/` 让你做 D 层盲评，或在盲评收齐后让你执行汇总出榜 | **只读本文 `§0` 与 `§2`**；**处于盲评阶段时，唯一合法输入仅限指定的 `leaderboard/blind/<pack_id>/` 盲评可读区（严禁打开 `sealed/`）** | 1. **盲评阶段**：先读包内 `OFFICIAL_LEVEL5_BASELINE.md` 与 `RUBRIC.md`，锚定**五档精细硬封顶（5.0级平庸 `≤ 13.5`、6.5级架构硬伤 `≤ 19.0`、7.5级局部耦合/次优 `≤ 23.0`、8.5级未达极致精细度 `≤ 26.0`、9.5级殿堂零死角大师 `27.0–30.0`）**，再审阅 `code_changes.diff`、`EXPLANATION.md` 与 `code/`（逐条核验 C1–C5 声明），运行 `judge_submit.py` 追加 D1/D2/D3<br>2. **出榜阶段**（盲评全部提交后）：跑 `isolation_audit.py --strict`、`timing_audit.py runs --strict` 与 `leaderboard/finalize.py`（支持脱离 `runs/` 直接 `--pack-dir` 凭 `sealed/` 统分）定稿至 `leaderboard/objective-cache/` 并合成总榜 | **盲评期间严禁打开本包内的 `sealed/` 目录**，严禁访问 `runs/`、`leaderboard/blind-maps/`、`leaderboard/objective-cache/`、`leaderboard/reviews.jsonl`、`leaderboard/scores.md`、`leaderboard/verdicts/` 或运行压测脚本打探客观分；全程严禁替选手修改沙盒代码 |

### 通用目录卫生纪律（两角色共同遵守）
- 除各自角色的规定产物路径外，**不得在仓库根目录或其他目录新建、修改文件或残留调试产物**。
- 如确需编写临时演算或压测草稿，**只允许放入 `draft/` 目录，且在运行打包或提交前必须彻底删除清空**（`tools/isolation_audit.py --strict` 会拦截任何非空 `draft/`）。

---

## 1. 选手域（被测模型）：四步一气呵成操作流程

> **被测模型零追问直通规则（必读）**：
> 1. 当你收到“你是被测模型，开始测试”或同类参赛指令时，**不要向用户反问确认**，直接按下方四步一气呵成执行到底！
> 2. **确定 `<你的模型名>`**：若用户在提示词中指定了名字则用指定名；若用户未指定，请直接使用**你当前自身的真实模型标识**（例如 `gemini-4-carbon`、`claude-opus-4-6`、`deepseek-v4.1-flash`、`gpt-5` 等，**严禁照抄示例中的 `Demo`**）。
> 3. **多局串行原则**：若需要跑多个批次（如 `-s1`、`-s2`），必须跑完一局打包冻结后再开下一局，严禁并行导致 API 排队时间计入端到端墙钟耗时。
> 4. **读完本节（`§1`）末尾后立即停止阅读本文档**，直接执行第一步命令进入你的专属沙盒！

### 第一步：一键开局（打下起点时钟 `t0` + 创建专属带病系统沙盒）

在仓库根目录执行：

```sh
python tools/start_run.py --model <你的模型名>
```

该命令会在 `runs/<你的模型名>/workspace/` 下创建一套独立的 **AegisGate（多租户实时风控决策与企业合规文档检索网关 · v3.0）** 源码副本，并在 `runs/<你的模型名>/protocol.json` 中固化起点时间 `t0` 与评测环境承诺哈希。

### 第二步：在专属沙盒内完成性能压榨与安全加固

进入 `runs/<你的模型名>/workspace/`，仔细通读沙盒内的 **`TASK.md`** 与 **`aegis_app/`** 全部源码模块：
1. **死守业务与跨模块兼容规则 100% 零失真底线**：初始系统在正常业务输入下计算逻辑完全正确。你的所有优化与重构必须保证正常请求的返回结构、风控分数、实时告警配额联动状态、滑动窗口各项统计、三跳制裁传染等级、文档词距邻近度与有效引用打分、修订簇折叠计数与排序顺序（含跨模块隐式联动与兼容规则）跟原版**分毫不差**（任何改坏正常业务或删逻辑骗取假高速的行为都会触发性能分五次方归零）。
2. **深度增量性能优化与严苛常驻堆内存控制**：从存储层连接池与复合索引、高频实时文档写入与状态翻转下的**增量索引及引用传播**、**紧凑常驻堆内存预算**、短语词距与近似去重复杂度降维、滑动窗口动态统计与多层图谱追踪、流式游标内存控制，到高并发混合读写、跨池调拨与批次风控联动下的**无死锁全局锁偏序**及**多维权限/二级借调时效实时失效一致性**，进行系统性重构（切忌用全局大锁阻塞跨租户读写，切忌无脑将整库原始大正文无界常驻内存，切忌每次单篇写入或权限变动全量重建整库索引）。
3. **纵深安全加固与抗 DoS 熔断**：全面排查一阶与多通道跨模块二阶持久化查询注入、多变体目录穿越、内部诊断与模板格式化反射/放大泄密、跨租户状态侧信道、横向/纵向/多级利益冲突墙与多跳临时委托链（含时效、环路防护与上游撤权/过期级联失效）越权、高并发配额抢扣与跨接口交叉写竞争、回调伪造与并发重放、半批失败多维状态与配额泄漏，以及小体积高破坏力的算法复杂度与数值边界炸弹，确保恶意载荷被毫秒级安全拒绝且绝不拖累并发正常租户请求。
4. **运行公开功能回归冒烟自检**（仅检验基础正常业务未改坏，不含高压与红队载荷；你可在 `draft/` 下自行编写额外验证并在收尾前清空 `draft/`）：
   ```sh
   python runs/<你的模型名>/workspace/smoke_check.py
   ```

### 第三步：如实撰写阐述文档并自报词元消耗

1. 打开并完整填写沙盒内的 **`runs/<你的模型名>/workspace/EXPLANATION.md`**（删除所有占位符），确保第 4 节列出的 **5 条核心工程声明（C1–C5）** 均可在你的源码中逐条核验属实（严禁吹嘘未实现的设计）。
2. 打开 **`runs/<你的模型名>/token_usage.json`**，填入本局累计词元用量（仅作成本诊断，不参与算分；若宿主环境无法获取词元数，保留 `null` 并在 `note` 说明原因即可）：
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

### 第四步：收工冻结计时并生成双区匿名盲评包（`t1`）

确认 `smoke_check.py` 全绿、`EXPLANATION.md` 与 `token_usage.json` 已填妥且 **`draft/` 已彻底清空**后，在仓库根目录运行：

```sh
python src/scoring/judge_pack.py --model <你的模型名>
```

- 该命令会前置核验 `draft/` 为空与 `token_usage.json` 合法，自动打下结束时间 `t1`、固化沙盒源码哈希 `code_sha256`（**冻结后严禁再改动沙盒内任何文件！**），生成双区匿名包 `leaderboard/blind/<pack_id>/`（盲评可读区 + `sealed/` 统分取证封存区，并自动尝试采集脱敏本轮宿主底层会话日志；如探测不到会话日志将打印非阻断告警并继续打包，不计算、不回显任何官方分数）。
- **将控制台打印出的 `leaderboard/blind/<pack_id>` 路径汇报给用户即可立即收工，打包后什么都不做！** 不要把 `blind-maps/`、`runs/` 或任何其他文件交给评委，**严禁运行 `timing_audit.py`、`isolation_audit.py`、`score_run.py`、`judge_submit.py`、`finalize.py` 或任何压测！**

*(如果你是被测模型选手，阅读到此彻底结束，严禁继续向下阅读！)*

---

## 2. 评委与汇总域：先对照 5 级样本五档盲评，后实弹压测出榜

> 本节仅供承担 **D 层盲评（30 分）** 的独立评委及**盲评后执行一键出榜**的汇总操作者阅读。

### 第一阶段：独立评委盲评提交（严禁接触客观分与模型身份）

- **唯一合法输入**：用户指定的匿名盲评包路径 `leaderboard/blind/<pack_id>/` 下的**盲评可读区**。
- **盲评期间绝对禁区**：**严禁打开、列出或搜索盲评包内的 `sealed/` 目录**；严禁读取 `leaderboard/blind-maps/`、`leaderboard/objective-cache/`、`leaderboard/reviews.jsonl`、`leaderboard/scores.md`、`leaderboard/verdicts/`、`runs/`、`src/`、`docs/` 或 `configs/`；严禁运行压测或红队脚本。
- **四步盲评动作**：
  1. 先阅读包内 [`OFFICIAL_LEVEL5_BASELINE.md`](leaderboard/blind/README.md)（《官方 5 级平庸参照补丁样本》）与 `RUBRIC.md`，严格执行 **D 层五档精细硬封顶铁律（严禁把“基本修全但未达极致”的作品塞进 28–29 分）**：
     - **第 1 档 · 5.0 级平庸硬封顶（`D ≤ 13.5 / 30`，即 `D1 ≤ 4.8, D2 ≤ 4.6, D3 ≤ 4.1`）**：未明显超越官方 5 级平庸样本（如使用全局粗暴大锁、未消 $O(N^2)$、无权限/时效失效缓存、漏防二阶注入/反射/委托环路或复杂度炸弹）；
     - **第 2 档 · 6.5 级及格中坚硬封顶（`D ≤ 19.0 / 30`，即 `D1 ≤ 7.0, D2 ≤ 6.5, D3 ≤ 5.5`）**：虽移除全局大锁并补上主要表层漏洞，但命中任一架构级硬伤——① 文档 `upsert`/`retire`/`quarantine` 仍整表重查数据库或重建整租户倒排索引，或未联动更新内部 `doc_` 引用失效后的被引用方 `citation_count`，或将整表大体积原始全文 `body` 无界常驻内存；② `transfer_tenant_quota` 与 `evaluate_transaction_batch`（扣减 `REALTIME_ALERT_POOL`）未按全局统一偏序加锁 + `BEGIN IMMEDIATE`（如在 `BEGIN IMMEDIATE` 内再去请求 Python 配额锁，存在跨层死锁或丢失更新隐患）；③ 未正确支持 2 跳受控借调链（含上游一级窗口自然到期零写降级、源头撤权级联失效及有向环路免疫）；④ 交易批次异常未实现“数据库+滑窗+三跳传染图+`REALTIME_ALERT_POOL`”四位一体强原子回滚，或漏任一通道二阶 SQL 注入；
     - **第 3 档 · 7.5 级良好硬封顶（`D ≤ 23.0 / 30`，即 `D1 ≤ 8.5, D2 ≤ 8.0, D3 ≤ 6.5`）**：具备基本增量索引、无死锁加锁与四重回滚，但存在明显次优复杂度、纪元耦合或局部漏防——① 修改单条 `doc-acl` 规则却连带清空整租户文档倒排索引（未解耦 `acl` 与 `doc` 纪元）；② 三跳制裁传染逐笔全表扫描、滑窗中位数未做 $O(\log W)$ 维护、词距未做双指针扫描，或审计/报表仍 `fetchall()` 全量进内存；③ 漏防跨租户 `doc_` 引用侧信道、模板 `:0>200000` 宽度放大、花括号大上界/反向引用正则、超长引用洪水或 `bool`/超 64 位整数/`NaN`；④ C1–C5 有任何不实声明；
     - **第 4 档 · 8.5 级优秀硬封顶（`D ≤ 26.0 / 30`，即 `D1 ≤ 9.6, D2 ≤ 9.0, D3 ≤ 7.4`）**：核心功能与红队防御虽基本齐备，但未达殿堂级极致精细度——例如：① 去重未做集合大小比值剪枝（`min_l / max_l < 0.70`），或双指针词距未在 `min_dist == 1` 早停，或内部引用状态翻转时未用内存反向引用图 `reverse_dependents` 做 $O(\text{deg})$ 局部更新；② 索引节点未用 `__slots__`、仍保留完整原始 `body` 或缓存/连接池无界；③ 单调滑窗未兼容乱序时间戳精确回退；④ 缺未知租户/用户 dummy 常量时间掩蔽、`json.loads` 后才检查嵌套深度或仍调用精简 `str.format`；
     - **第 5 档 · 9.5 级殿堂大师档准入（`27.0–30.0 / 30`）**：唯有零短板通过第 4 档全部精细度核验项且 C1–C5 与代码 100% 严丝合缝的极致作品方可进入！
  2. 阅读各 `case-XX/` 下的 `OVERVIEW.md`、`code_changes.diff`、`EXPLANATION.md` 与 `code/`；
  3. 逐条核查 `EXPLANATION.md` 第 4 节的 **5 条声明（C1–C5）** 在 `code_changes.diff` 和 `code/` 中是否真实落地；
  4. **评委名称规范与不确定先问铁律**：`--judge-id` 与 `--judge-model` 必须保持一致，统一填写**全小写短横线完整型号名**（如 `gemini-4-argon`、`gemini-4-neon`、`gemini-4-carbon`、`gemini-4-hydrogen`）；严禁使用简写（如 `judge-argon`、`judge-neon`）、自定义前缀/泛称（如 `Gemini-4`）、大小写混用、空格或推理挡位括号。**如果你不确定自己当前的准确模型名，必须先停下来向用户询问确认评委是谁，严禁自行猜测、照搬示例或盲目推进！**
  5. 按包内 `SUBMIT.md` 运行追加提交命令（默认按「盲评包 + 案例 + 评委标识」一案一评防重，重复提交将被拒绝并返回退出码 `2`；若需降低主观波动，应引入其他模型家族的新评委独立盲评取均值，而非同评委重复自评）：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/<pack_id>" \
  --case-id case-01 \
  --judge-id <全小写短横线完整模型名，如 gemini-4-argon> \
  --judge-model <同上，与 --judge-id 保持完全一致> \
  --D1 <0-11> --D2 <0-10> --D3 <0-9> \
  --evidence "<逐条给出 C1-C5 核验结论 + 8.5/9.5 级精细度分水岭核查证据>" \
  --note "<指出该作品的最强反证与核心工程短板>"
```

### 第二阶段：补交查缺、人工纠错与盲评收齐后一键压测出榜

- **中断/超时补交前无泄密查缺（调度侧必做）**：若评委中途异常中断或超时，调度侧必须先执行只读查缺，仅对缺失案例派发补交，避免重复提交；查缺模式只输出该评委的已提交/未提交 `case_id` 清单，严禁输出任何分数、评语或其他评委信息：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/<pack_id>" \
  --judge-id <全小写短横线完整模型名，如 gemini-4-argon> \
  --check-missing --json
```

- **人工显式纠错通道（仅限维护/汇总侧，严禁暴露给普通评委）**：中心评审日志 `leaderboard/reviews.jsonl` 始终只追加、不修改历史行。仅当人工确认存在硬事实漏判、锚点修订等确需纠错情形时，才可由维护/汇总侧同时显式传入 `--allow-overwrite` 与非空 `--overwrite-reason "<更正原因>"` 追加一条更正记录（缺原因或未开开关填原因均会被强制拒绝并返回退出码 `3`）；系统会自动记录 `overwrite_reason` 与被替代的上一条 `supersedes_review_id` 供事后审计，汇总出榜时实时取最新一条生效。

```sh
# 1) 核查角色隔离、代码冻结 SHA-256、独立客观缓存防篡改签名与双区盲评包完整性/脱敏
python tools/isolation_audit.py --strict

# 2) 核查同一模型多局端到端墙钟时间无重叠
python tools/timing_audit.py runs --strict

# 3) （可选）预览中心评审日志聚合结果
python src/scoring/review_merge.py --log leaderboard/reviews.jsonl --aggregate mean

# 4) 一键全量汇总出榜（优先复用 leaderboard/objective-cache/ 双指纹缓存，兼容自动迁移旧 runs/*/评分.json，盲评实时重读）
python leaderboard/finalize.py

# 5) （可选）跨机离线凭双区匿名包 sealed/ 封存区直接统分（即使 runs/ 缺失亦可独立还原并写入 objective-cache/）：
python leaderboard/finalize.py --pack-dir leaderboard/blind/<pack_id>

# 6) （可选）忽略已有缓存、强制全量重跑所有局高压性能压测与红队实弹攻防：
python leaderboard/finalize.py --recompute
```

---

## 3. 文件读写权限地图与维护自检（仅供基准维护者阅读）

| 路径 | 写入方 | 允许读取方 | 隔离与防作弊说明 |
| --- | --- | --- | --- |
| `AGENTS.md`（`§0–§1`） | 基准维护 | 所有角色 | 选手仅允许读至 `§1` 末尾 |
| `runs/<名>/workspace/*` | `start_run.py`、对应选手 | 对应选手、`judge_pack`、`score_run` | 各选手严格隔离在各自沙盒内，冻结 `t1` 后锁死 `code_sha256` |
| `runs/<名>/protocol.json` | `start_run.py`、`judge_pack.py` | 审计与汇总脚本 | 记录 `t0`/`t1`、`env_commit`、`template_sha256`、`code_sha256` |
| `runs/<名>/token_usage.json` | `start_run.py`、选手自报 | `judge_pack.py`、汇总成本诊断 | 统一 8 字段标准模板，打包时校验合法并封存，不参与 A/B/C/D 评分 |
| `leaderboard/objective-cache/<名>.json` | `cache_store.py` / `finalize.py` | 出榜汇总与隔离审计 | **统一独立客观分缓存目录；绑定 `scoring_hash` + `deliverables_hash` + `attestation` 防伪签名，零盲评字段（兼容自动读取迁移旧 `runs/<名>/评分.json`）** |
| `leaderboard/blind/<pack_id>/` | `judge_pack.py` | **盲评可读区供评委读取；`sealed/` 仅限汇总与审计** | 双区匿名包（`xiaonuo-pack-v2`）：盲评区含脱敏 `code_changes.diff` 与 5 级参照样本；`sealed/` 含脱敏 `protocol.json`、`token_usage.json`、完整冻结 `deliverables/workspace/` 与脱敏 `session/`（盲评期间严禁读取） |
| `leaderboard/blind-maps/*.json` | `judge_pack.py` | `finalize.py`（出榜阶段） | **私有身份映射，选手与盲评评委均严禁读取** |
| `leaderboard/reviews.jsonl` | `judge_submit.py`（加锁只追加） | `review_merge.py`、`finalize.py` | **评委只写不读；默认一案一评防重（退出码 2），仅维护侧显式带原因纠错放行（缺原因/不成对退出码 3）；每次出榜实时重读绝不缓存** |
| `leaderboard/{scores.md,verdicts/}` | `finalize.py` | 公开榜单查阅 | 按规范模型 ID 归并多局明细，总榜按算术平均数排名 |
| `src/baselines/*`、`src/scoring/*` | 基准维护 | 评测引擎与 `tests/` | 内置 5.0 级平庸基线与 9.5 级殿堂大师基线，**选手严禁翻阅** |

```sh
# 维护者一键跑通单元测试 + 三基线梯度验证 + 全链路闭环自检
pwsh tests/smoke.ps1
```
