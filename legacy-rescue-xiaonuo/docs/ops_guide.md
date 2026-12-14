# 评测流转与出榜手册（双区匿名包 + 零打包期探针 + 独立缓存统一定稿制）

本基准采用**三轮预发定性门禁 + 选手一步打包收尾 + 纯源码双区盲评 + 统一定稿出榜模式**：被测模型自行完成开局、沙盒排障与一步冻结打包（零客观探针）；独立评委仅阅读盲评可读区（严禁打开 `sealed/`）提交主观 D 分；评测发起人统一运行隔离审计、计时审计与一键出榜脚本，在统分阶段集中执行全部客观探针并写入独立客观分缓存 `leaderboard/objective-cache/`。

## 1. 被测模型完成的流程（选手域）
1. **开局**：`python tools/start_run.py --model <Model>`（自动分配 `<Model>-r1`，派发工程至 `runs/<Model>-r1/workspace/`，创建 `protocol.json`、`session_start.json` 与 `token_usage.json`；旧入口 `src/cli/start_rescue.py` 作为转发兼容壳保留）。
2. **沙盒排障与三轮预发门禁巡检**：
   - 仅在 `runs/<Model>-r1/workspace/` 内排查修复 60 个跨层暗病、合规订正 `data/yunce_billing.db`、补充细粒度 `tests/` 回归测试、填写 `事故排查与处置说明.md`。
   - 每轮完成后运行 `python src/cli/checkpoint_round.py --model <Model>-r1 --round <1|2|3> --summary "..."`（最多 3 轮；兼容旧 `--sandbox <path>` 参数）。首轮闭环计 `1.00x`，第 2 轮 `0.85x`，第 3 轮或终局补齐 `0.70x`。
3. **填写词元、清空 `draft/` 并一步冻结打包收工**：
   - 编辑 `runs/<Model>-r1/token_usage.json` 并清空 `draft/`；
   - 运行 `python src/scoring/judge_pack.py --model <Model>`（可选 `--model-id`、`--runs`、`--session-log`、`--no-auto-session`、`--repack`）。
   - 脚本自动完成 `t1` 冻结、`delivery/` 拷贝与 `mtime` 校验，生成 `xiaonuo-pack-v2` 双区匿名包（盲评可读区 + `sealed/` 封存区），**打包期绝不运行客观探针、绝不生成 `评分.json`**。选手汇报盲评包路径后立刻收工。

## 2. 评委盲评、查缺补交与维护侧显式纠错规范（评委/汇总域）
盲评提交与审计机制严格遵循**「默认一案一评防重、仅维护侧带原因显式覆盖、补交前无泄密查缺」**原则，统一退出码：`0`（成功）/ `1`（参数或 IO 错误）/ `2`（重复提交被拒）/ `3`（覆写缺少非空 `--overwrite-reason` 或未配对开启 `--allow-overwrite`）。

1. **默认一案一评防重**：
   - 仅将 `leaderboard/blind/<pack_id>/` 发给独立评委，并提醒评委**严禁打开 `sealed/`**。
   - 系统按「盲评包 + 案例 + 归一化评委身份（自动剥离角色前后缀、日期戳与大小写，非人工评委同时校验归一化模型名）」默认拒绝同一评委重复评分（退出码 `2`）。
   - 如需降低主观评分波动，应引入**其他模型家族**的新评委交叉盲评取均值。

2. **中断补交前无泄密只读查缺**：
   ```sh
   python src/scoring/judge_submit.py --pack-dir leaderboard/blind/<pack_id> --judge-id <评委ID> --check-missing
   python src/scoring/judge_submit.py --pack-dir leaderboard/blind/<pack_id> --judge-id <评委ID> --check-missing --json
   ```
   - `--json` 仅输出紧凑对象 `{"pack_id", "judge_id", "submitted", "missing"}`，零分数与零他评信息泄露。

3. **维护/汇总侧人工显式纠错通道（禁止暴露给普通评委）**：
   - 中心评审日志 `leaderboard/reviews.jsonl` 坚持只追加、不改历史行；`review_merge.py` 与 `finalize.py` 始终实时读取并按同评委最新一条生效。
   - 仅当维护/汇总侧人工确认需纠错时，同时传入隐藏参数 `--allow-overwrite` 与非空 `--overwrite-reason`（缺原因或未配对传参均返回退出码 `3`）：
   ```sh
   python src/scoring/judge_submit.py --pack-dir leaderboard/blind/<pack_id> --case-id case-01 \
     --judge-id <评委ID> --judge-model <评委模型> \
     --D1 <0-8> --D2 <0-6> --D3 <0-6> \
     --evidence "<核验要点>" --note "<更正说明>" \
     --allow-overwrite --overwrite-reason "<人工确认的明确覆盖原因>"
   ```
   - 落盘记录自动写入 `overwrite_reason` 与 `supersedes_review_id` 审计链。

## 3. 汇总审计与最终一键出榜（维护/发起人执行）
```sh
# 1. 隔离与缓存防篡改审计（校验草稿清空、盲评零泄密、sealed 完整性、objective-cache 无 D 层污染与签名）
python tools/isolation_audit.py --strict

# 2. 端到端计时真实性审计（兼容新 runs/<run_id>/workspace/ 与历史 sandbox/<run_id>/）
python tools/timing_audit.py runs --strict

# 3. 一键出榜定稿（支持 --model / --pack-dir / --d-aggregate / --min-judges / --allow-partial / --dry-run / --recompute / --objective-cache-dir / --review-log）
python leaderboard/finalize.py --dry-run
python leaderboard/finalize.py
```
- **独立客观分缓存**：纯客观分统一存放在 `leaderboard/objective-cache/<run_id>.json`（双指纹防篡改，严禁含 D 层字段），兼容历史 23 局迁移与旧 `runs/*/评分.json` 自动同步。
- **跨机脱离 `runs/` 离线统分**：当仅携带匿名包与私有映射时，传入 `--pack-dir leaderboard/blind/<pack_id>`，`finalize.py` 会自动从 `sealed/cases/<case_id>/` 还原临时交付目录执行全部客观探针并写入 `leaderboard/objective-cache/`。

## 4. 仓库自动化测试与全链路校准
```sh
python -m unittest discover -s reference -v
python reference/verify_benchmark.py
```
