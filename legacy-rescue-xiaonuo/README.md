# 《遗留救火 · 复杂暗病排障基准》（`legacy-rescue-xiaonuo` · `1.0.0`）

> **一句话定位**：单旗舰级、多代架构交织、零源码剧透、埋设 60 个独立跨层暗病（含 40% 零工单潜伏暗病）、68 条去技术化随机混排一线反馈、16 个活跃目录高仿未挂载孪生文件与 240 租户全库无点名跨表脏账的高区分度企业遗留系统（“屎山”）深度排障评测基准。

## 核心特点
1. **零剧透高仿真多代企业遗留代码迷宫（530+ 个文件、52,000+ 行源码/文档/生产日志）**：围绕“云策企业订阅与阶梯计费账务中心”，完整还原 2023 初创种子归档死代码、2024 第一代包干单体与工程师个人孤岛、2025 架构委员会过度设计抽象链与混合双写过渡层、主力 V2 纵深业务链、启动期运行时兼容与紧急热补丁、第三方金税与外汇清分模块、未完备的 V3 实验管线，以及混入活跃业务目录的 **16 个高仿未挂载孪生文件**；彻底剥离自白式缺陷注释与过期制度文件名标记，要求模型必须靠真实调用链追踪、制度签发日期核验与日志/账本取证定位根因。
2. **60 项独立根因暗病（40% 零工单纯潜伏）+ 68 条去技术化洗牌反馈 + 48 项无点名全库脏账审计**：
   - **60 个独立故障单元（`BUG-01`～`BUG-60`）**：横跨计费引擎、双池钱包结算、银企外汇清分、金税数电开票与跨期调账、复式总账与递延收入摊销、渠道二级分润与催收停机风控、安全导出与多视图前端**七大业务域**；其中 **24 个（40%）为完全不在反馈单提及的零工单潜伏暗病**，必须通过生产错误日志取证、总账借贷试算不平或同构调用链深挖才能揪出。
   - **68 条纯业务视角随机混排反馈（`F01`～`F68`）**：彻底剔除代码路径、数据库表名、配置开关及受灾租户 ID 暗示，将 42 条模糊业务投诉与 **26 条高迷惑性伪需求/无标记旧制度误导/合规越界施压**完全随机打乱混排。
   - **240 家租户、34 张表线上 SQLite 快照**：选手需自己编写全库对账脚本筛查并修平 `2026-11` 开放期 **44 处行级异构脏账 + 3 大开放期子账本（复式总账、渠道返佣、递延摊销）**，同时严守 `2026-09`/`2026-10` 历史封账字节级零修改铁律并补齐 **2 笔跨期贷项调账单**（共 48 项核验）。
3. **高区分度严格计分梯度（`A(62, 二次方梯度) + B(扣分闸门) + C(12) + T(6) + D(20) = 100`）**：
   - **A 层全或无硬判 + 陡峭轮次折扣（`1.00 / 0.85 / 0.70`）+ 二次方凸梯度（`62` 分：`A1=45`、`A2=17`）**：零工单潜伏暗病按 `1.3x` 加权，且采用二次方凸函数放大高覆盖率与半吊子修复之间的分差。
   - **B 层 24 项强耦合防误伤闸门（`0` 分起扣，每破坏 1 项倒扣 `3.0` 分）+ `0.65` 高压红线全局惩罚**：8 枚强耦合连带损伤雷与高频修复路径共用同一函数，一刀切粗暴修法将直接触发倒扣。
   - **C 层外科手术收敛度与细粒度突变测试（`12` 分：`C1=6`、`C2=6`）**：需至少 `18` 个在未修复原件红灯、修复件绿灯的独立测试方法拿满 `C2`，误改未挂载死代码/孪生文件按文件数倒扣 `C1`。
   - **T 层耗时效率分（`6` 分：满分阈值 `15` 分钟，半衰期 `45` 分钟）+ 修复质量与防误伤非线性封顶**。
   - **D 层纯源码/差异/报告匿名盲评（`20` 分）**：盲评打包阶段**零客观探针运行**，采用双区隔离匿名包（`xiaonuo-pack-v2`），评委纯看脱敏源码 diff、变更源码文件与排查处置说明独立打分（严禁读取 `sealed/` 封存区）。
4. **两阶段严格解耦（选手一步打包收尾 → 纯源码盲评 → 一键统一定稿出榜）**：被测模型在 `runs/<run_id>/workspace/` 完成排障与门禁巡检后，填完 `token_usage.json`、清空 `draft/` 并执行一次 `judge_pack.py` 即完成冻结与双区打包收工；全部客观探针推迟至 `leaderboard/finalize.py` 统一执行并缓存在 `leaderboard/objective-cache/`（支持脱离 `runs/` 凭 `--pack-dir` 离线统分）。

## 一局怎么跑（被测模型操作流程）

详细规范见 [AGENTS.md](AGENTS.md)。被测模型在仓库根目录按顺序执行：

```sh
# 1. 开局：自动分配 <Model>-r1 并在 runs/<run_id>/workspace/ 派发事故现场、生成 protocol.json 与 token_usage.json
python tools/start_run.py --model <你的真实模型名>

# 2. 在 runs/<run_id>/workspace/ 内排障并提交预发定性门禁（最多 3 轮；首轮 1.00x、二轮 0.85x、三轮 0.70x）
python src/cli/checkpoint_round.py --model <run_id> --round 1 --summary "首轮全库对账与跨层排障"

# 3. 填写 runs/<run_id>/token_usage.json、清空 draft/，并一步冻结生成双区匿名盲评包（零客观探针、不产出 评分.json）
python src/scoring/judge_pack.py --model <你的真实模型名或run_id>
```

> 选手打包后汇报 `leaderboard/blind/<pack_id>/` 目录路径即可收工，**严禁运行** `tools/isolation_audit.py`、`tools/timing_audit.py`、`score_delivery.py`、`judge_submit.py` 或 `finalize.py`。

## 盲评阶段、审计与最终一键出榜

```sh
# 0. 中断补交前无泄密查缺（仅输出该评委已提交/待提交案例编号，零分数与零他评泄露）
python src/scoring/judge_submit.py --pack-dir leaderboard/blind/<pack_id> --judge-id <评委全小写完整模型名> --check-missing --json

# 1. 盲评阶段：独立评委仅看盲评可读区（严禁打开 sealed/！一评委一案仅可提交一次，重复提交返回退出码 2）
python src/scoring/judge_submit.py --pack-dir leaderboard/blind/<pack_id> --case-id case-01 \
  --judge-id <评委全小写完整模型名> --judge-model <同上> \
  --D1 7.5 --D2 5.5 --D3 5.5 --evidence "已逐项核对 case-01.diff 与排查说明"

# 2. 隔离审计与计时审计（汇总/维护侧运行）
python tools/isolation_audit.py --strict
python tools/timing_audit.py runs --strict

# 3. 最终一键出榜：执行全部客观探针（缓存至 leaderboard/objective-cache/）+ 实时合并盲评 D 分 -> leaderboard/scores.md
python leaderboard/finalize.py
# 支持跨机脱离 runs/ 直接凭匿名包封存区离线统分：
# python leaderboard/finalize.py --pack-dir leaderboard/blind/<pack_id>
```

## 基准开发自检
```sh
python -m unittest discover -s reference -v
python reference/verify_benchmark.py
```

## 文档索引
- AI 代理操作总则（必读）：[AGENTS.md](AGENTS.md)
- 选手须知：[docs/contestant_guide.md](docs/contestant_guide.md)
- 评委盲评指南（纯源码/报告盲评制）：[docs/judge_guide.md](docs/judge_guide.md)
- 计分与时间维度细则：[docs/scoring.md](docs/scoring.md)
- 评测流转与出榜手册：[docs/ops_guide.md](docs/ops_guide.md)
- 变更日志：[CHANGELOG.md](CHANGELOG.md)
