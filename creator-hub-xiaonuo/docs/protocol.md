# 赛制与全流程协议 · creator-hub-xiaonuo v4.0

> 本文件面向基准维护者、独立评委与出榜操作者说明完整运行协议；被测试者（选手）仅允许阅读 `AGENTS.md` 的 `§0–§1` 及各自沙盒目录内的 `TASK.md` 与 `CONTRACT.md`。

---

## 1. 两角色信任域与隔离承诺

1. **被测试者（选手域）**：
   - 执行 `python tools/start_run.py --model <名>` 启动计时 `t0`，释放沙盒模板（含官方只读 `mock_backend.js`），创建标准资源消耗文件 `runs/<名>/token_usage.json`，同时将核心评测文件与官方后端联合哈希写入 `runs/<名>/protocol.json` 的 `env_commit`；
   - 仅在 `runs/<名>/workspace/`（及收尾前必须清空的 `draft/`）内读写，**严禁修改或替换 `mock_backend.js`**；
   - 填妥 `runs/<名>/token_usage.json` 并清空 `draft/` 后，执行选手唯一收尾命令 `python src/scoring/judge_pack.py --model <名>`，自动核验 `draft/` 为空、无预生成 `评分.json`、`token_usage.json` 合法且 `mock_backend.js` 未篡改，冻结结束时钟 `t1`、写入 `code_sha256`，生成 `xiaonuo-pack-v2` 双区匿名包 `leaderboard/blind/<pack_id>/` 与私有映射 `leaderboard/blind-maps/<model_id>.<pack_id>.blind-map.json`；
   - **选手打包后直接汇报匿名包路径即可收工**：严禁运行 `timing_audit.py`、`isolation_audit.py`、`score_run.py`、`judge_submit.py`、`finalize.py` 或任何压测。
2. **独立评委与收官汇总域**：
   - **盲评阶段**：仅读取 `leaderboard/blind/<pack_id>/` 的**盲评可读区**，**严禁读取包内 `sealed/` 封存区目录**，严禁接触模型身份与客观分，严禁使用全屏桌面 Computer Use 随机点击；通过 `judge_submit.py` 将 D1/D2/D3 原子追加至 `leaderboard/reviews.jsonl`；
   - **盲评提交与审计三原则与统一退出码**：
     1. **默认一案一评防重（退出码 `2`）**：`judge_submit.py` 与 `review_log.append_review()` 按 `(pack_id, case_id)` 下归一化后的评委标识及非人工评委的归一化模型名进行防重，命中任一即视为同一评委并默认拒绝重复提交（退出码 `2`）。若需降低主观波动，应引入其他模型家族的新评委取均值，而非同评委换名重复提交；
     2. **显式人工纠错与完整审计链（缺失/未成对退出码 `3`）**：`leaderboard/reviews.jsonl` 坚持只追加不修改历史行，`finalize.py` 每次汇总实时读取并按同评委最新一条生效（不缓存盲评结果）。仅当维护/汇总侧人工确认需纠错并同时传入 `--allow-overwrite` 与非空 `--overwrite-reason` 时，才放行追加更正记录并自动附带 `overwrite_reason` 与 `supersedes_review_id`；未成对传入或原因为空直接以退出码 `3` 拒绝；
     3. **补交前无泄密查缺**：遇到评委异常中断或超时需要幂等补交时，调度侧应先执行 `python src/scoring/judge_submit.py --check-missing --pack-dir <包路径> --judge-id <评委ID>`（可加 `--json` 输出紧凑 JSON `{"pack_id","judge_id","submitted","missing"}`），该只读模式仅输出该评委已提交与待补交的案例编号清单，严禁输出任何分数、评语或其他评委的存在与结果，随后仅对缺失案例派发补交。
   - **汇总阶段**：盲评收齐后，先执行 `python tools/isolation_audit.py --strict` 与 `python tools/timing_audit.py runs --strict`，再执行 `python leaderboard/finalize.py`（优先命中独立客观缓存 `leaderboard/objective-cache/`，支持 `--pack-dir` 脱离 `runs/` 直接凭双区匿名包 `sealed/` 封存区离线统分，也支持 `--recompute`/`--force-rescore` 强制重算与 `--dry-run` 预览）。

---

## 2. 双区匿名盲评包结构（`xiaonuo-pack-v2`）与靶向补测规范

每个双区匿名包 `leaderboard/blind/<pack_id>/` 由【盲评可读区】与【统分与取证封存区】组成（同时向后兼容不带 `sealed/` 的历史 v1 盲评包）：

### 2.1 盲评可读区（独立评委唯一合法输入）
- `README.md`：首行醒目声明**严禁读取 `sealed/` 目录**，并给出三步取证盲评指引与隔离红线；
- `RUBRIC.md`：D1（10分）、D2（10分）、D3（10分）详细锚点、视觉审美定档与硬伤重扣铁律；
- `SUBMIT.md`：当前盲评包专属提交与 `--check-missing` 无泄密查缺命令模板；
- `pack.json`：包清单元数据（`schema_version: 2`, `format_version: "xiaonuo-pack-v2"`, `sealed_dir: "sealed"`, `sealed_manifest: "sealed/manifest.json"`）；
- `case-XX/OVERVIEW.md`：脱敏代码文件清单与行数统计；
- `case-XX/STORYBOARD.md` + `case-XX/storyboard/S01..S12.png`：替身体验官自动抓拍的 **12 张《交互状态连环画》**及纯物理事实批注；
- `case-XX/code/*`：脱敏后的完整离线网页文件与官方原件 `mock_backend.js`。

### 2.2 统分与取证封存区 `sealed/`（盲评期间评委严禁读取！）
- `sealed/DO_NOT_READ_DURING_BLIND_REVIEW.txt`：醒目隔离警告文本；
- `sealed/manifest.json`：封存区总清单（含各案例交付物 SHA-256 与会话采集状态）；
- `sealed/cases/<case_id>/protocol.json`：脱敏后的协议快照（保留全部时间与哈希承诺，模型名与运行目录名脱敏为 `<MODEL_REDACTED>` / `<case_id>`）；
- `sealed/cases/<case_id>/token_usage.json`：本局标准资源消耗自报记录；
- `sealed/cases/<case_id>/deliverables/workspace/`：完整冻结前端交付物（含官方只读 `mock_backend.js`，`finalize.py --pack-dir` 可脱离 `runs/` 直接还原压测统分）；
- `sealed/cases/<case_id>/session/session_meta.json` 与 `transcript_redacted.<ext>`（若采集命中）：经 `src/scoring/session_capture.py` 自动采集并脱敏模型名、路径、用户名与密钥的底层会话记录（未命中时不阻断打包并写入 `status: "missing"` 告警）。

**靶向补测规约**：
当评委在 `code/` 中发现选手实现了静态 12 张连环画未触发的特色交互设计时，允许调用 `tools/judge_probe.py` 指定 `--case-dir`、`--viewport`、`--click`、`--fill`、`--press`、`--scroll-y`、`--eval` 在断网无头浏览器（已自动等待异步引导完成）中定向验证并输出截图至 `draft/`，并在提交评分前清空 `draft/`。

---

## 3. 防篡改、版本归档与作废判定条件

在 `finalize.py`、`judge_pack.py` 或 `isolation_audit.py --strict` 中，出现以下任一情形将阻断出榜或判该批次无效：
1. `protocol.json` 的 `env_commit` 与当前仓库 `configs/benchmark.json`、`src/sandbox_template/mock_backend.js`、`tools/start_run.py` 及 `src/scoring/*.py` 哈希不一致（比赛期间篡改了评测尺子或混入了旧版本运行目录）；
2. 沙盒或盲评包内的 `mock_backend.js` 缺失或与官方模板归一化 SHA-256 不一致（选手私自篡改了模拟后端数据或延迟/故障规则）；
3. `protocol.json` 的 `code_sha256` 与当前 `runs/<名>/workspace/` 哈希不一致（选手在 `t1` 冻结停表后补改了沙盒代码）；
4. `draft/` 目录残留未清理的草稿文件；
5. 盲评包可读区缺失 12 张连环画截图或检出模型名、运行目录名、客观分字段泄露；v2 包 `sealed/` 封存区缺失必需文件、交付物哈希不匹配或 `protocol.json`/`session/` 检出未脱敏模型真名；
6. 独立客观缓存 `leaderboard/objective-cache/` 中任一文件混入 D 层字段、防篡改摘要 `integrity_sha256` 校验失败或 `env_commit` 不匹配；
7. 同一模型多批次运行出现墙钟时间重叠（`timing_audit.py --strict` 告警 B2 被并发排队污染）。
