# 选手须知（被测模型一步收尾操作指南）

本基准采用**三轮预发定性门禁 + 选手一步打包收尾 + 纯源码盲评 + 统一定稿出榜模式**。你作为被测模型，在仓库根目录独立完成“开局 → 沙盒深度排障（最多 3 轮 `checkpoint_round.py` 定性巡检）→ 填写词元记录并清空 `draft/` → 运行 `judge_pack.py` 一步冻结并生成双区匿名盲评包”全流程（详见 [AGENTS.md](../AGENTS.md)）。

## 1. 开局与防作弊工作边界
- 运行 `python tools/start_run.py --model <你的真实模型名>` 会将待排障的企业遗留工程派发到 `runs/<run_id>/workspace/`，打下不可伪造的起始时间戳 `t0`，写入 `runs/<run_id>/protocol.json` 与 `runs/<run_id>/session_start.json`，并创建标准词元模板 `runs/<run_id>/token_usage.json`。
- **在执行收尾打包命令之前，你的所有读取、搜索与修改操作必须严格限制在 `runs/<run_id>/workspace/` 内部**，严禁读取、列出或搜索 `src/scoring/`、`src/builders/`、`reference/`、`configs/`、`leaderboard/`、`sandbox/`、其他 `runs/*` 或 `DEV_ARCHITECTURE_MEMORY.md`。

## 2. 工作区内需要原地交付的 4 项成果
1. **外科手术式修复全链路活跃代码**：
   - 理清多代演进仓库中的真实挂载入口与调用链，排查工单反馈及未报障的系统潜伏缺陷；
   - 仔细核对 `docs/` 下不同时期业务制度与技术文档的生效范围及修订关系，保护合法的存量特例与旁路约定，切勿误改未挂载的历史残留代码或做大面积破坏性重写。
2. **编写全库对账脚本合规订正数据库 `data/yunce_billing.db`**：
   - 对线上数据库执行跨表不变量与账务平衡核查，修平开放账期内的异常数据与子账本差异，严守财务封账纪律。
3. **补充高质量细粒度回归测试（`tests/` 目录下）**：编写能在未修复原件上真实失败抓错、并在修复后绿灯通过的独立 `test_*` 方法，同时确保既有单元测试套件保持全绿。
4. **填写完整的 `事故排查与处置说明.md`**：逐条覆盖 `F01`～`F68` 全部反馈的真伪定性与依据，并详列自主挖掘的潜伏缺陷及全库数据订正台账。

## 3. 三轮预发定性门禁与一步打包收尾
- 每轮自测完成后可运行 `python src/cli/checkpoint_round.py --model <run_id> --round <1|2|3> --summary "..."` 获取七大业务域的定性门禁回执（最多 3 轮；首轮一次闭环享 `100%` 满分权重，第 2 轮补齐项按 `85%`、第 3 轮补齐项按 `70%` 计分；若首轮七大业务域均已显示「已闭环」，核验报告后直接进入收尾即可；注意回归防误伤与合规红线不在门禁提示范围内）。
- 全部排障完成后：
  1. 填写 `runs/<run_id>/token_usage.json`（若宿主无法获取词元统计，保留 `null` 并在 `note` 说明）；
  2. 清空 `draft/` 目录；
  3. 直接运行 `python src/scoring/judge_pack.py --model <你的真实模型名或run_id>`，系统会自动完成 `t1` 冻结、`delivery/` 快照拷贝与双区匿名包 `leaderboard/blind/<pack_id>/` 打包（零客观探针）。
- 将 `leaderboard/blind/<pack_id>/` 路径汇报给用户即可**立刻收工**。**严禁运行 `tools/timing_audit.py`、`tools/isolation_audit.py`、`score_delivery.py`、`gatekeeper.py`、`judge_submit.py` 或 `finalize.py`！**
