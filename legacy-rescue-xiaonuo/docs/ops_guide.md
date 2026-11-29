# 评测流转与出榜手册（v4.1 三轮定性门禁 + 防重审计盲评统一定稿制）

本基准采用**三轮预发定性门禁 + 单次执行者收尾 + 盲评后统一定稿模式**：无需专职主控人员代敲沙盒命令，由被测模型自行完成从起局计时到生成匿名盲评包的全过程（选手阶段绝不提前生成正式得分），独立评委依据客观覆盖率硬锚点表完成盲评后，由评测发起人一键统一完成脚本客观分定稿与总分合成。

## 1. 被测模型自己完成的流程（选手域 · 含最多 3 轮预发定性门禁）
1. **起局**：`python src/cli/start_rescue.py --model <Model>`（自动分配 `sandbox/<Model-r1>` 并记录不可伪造的起始时间锚点 `t0`）。
2. **沙盒排障与三轮预发门禁巡检**：
   - 仅在 `sandbox/<Model-r1>/` 内排查修复 60 个独立跨层暗病（含 24 个零工单潜伏暗病）、自主编写全库对账脚本安全订正 `data/yunce_billing.db` 中 `2026-11` 开放期 44 处行级脏账 + 3 大子账本与 2 笔跨期调账单、补充细粒度 `tests/` 回归测试、填写完整覆盖 `F01`～`F68` 的 `事故排查与处置说明.md`（期间严禁读取 `src/scoring/`、`src/builders/`、`reference/`、`configs/`、`runs/`、`leaderboard/`、`DEV_ARCHITECTURE_MEMORY.md`）。
   - 每轮完成后运行 `python src/cli/checkpoint_round.py --sandbox sandbox/<Model-r1> --round <1|2|3> --summary "..."`（最多 3 轮）：系统自动冻结当前轮次快照、记录单轮耗时与累计耗时，并仅返回**七大业务域**的「已闭环 / 仍有异常未闭环」定性信号（隐去题目分母，且严格屏蔽伪反馈陷阱与封账红线状态）。首轮一次闭环计 `1.00x`，第 2 轮补齐项计 `0.85x`，第 3 轮或最终封包补齐项计 `0.70x`。若第 1 轮七大域已全部闭环，可直接进入下一步收工封包。
3. **收工封包**：`python src/cli/finish_rescue.py --sandbox sandbox/<Model-r1> --tokens-input <N> --tokens-output <N> --commands-count <N>`。
4. **计时校验与盲评打包**（仅提取脱敏探针状态与客观覆盖率硬锚点表，不落盘 `评分.json`）：
   - `python src/scoring/timing_audit.py runs --strict`
   - `python src/scoring/judge_pack.py --runs runs/<Model-r1>`

## 2. 评委盲评、查缺补交与维护侧显式纠错规范（评委/汇总域）
盲评提交与审计机制严格遵循**「默认一案一评防重、仅人工显式纠错放行、补交前无泄密查缺」**三项原则：

1. **默认一案一评防重**：
   - 仅将 `leaderboard/blind/<pack_id>/` 发给独立评委，评委严格遵守包内 `JUDGE_README.md` 与 `case-XX.md` 顶部的**客观覆盖率硬锚点封顶表**，运行 `src/scoring/judge_submit.py` 提交 `D1`/`D2`/`D3` 至 `leaderboard/reviews.jsonl`。
   - 系统按「盲评包 + 案例 + 归一化评委身份」默认拒绝同一评委对已评案例的重复提交（返回状态码 `2` 与明确重复提示）。评委身份归一化会自动转小写、剥离常见角色前后缀（如 `judge`/`reviewer`/`blind`/`评委`/`评审`）与 8 位日期戳，并按字母骨架与排序后的版本号/数字段生成指纹（保留 `5.3` vs `3.5` 等版本顺序差异与不同模型区分）；同时对非人工评委同步比对归一化模型名，防止换马甲重复评分。
   - 若需降低主观评分波动，应引入**其他模型家族的新评委**交叉盲评取均值，而非由同一评委反复自评。

2. **调度侧中断补交：先查缺、再仅派发缺失案例（无泄密）**：
   - 当评委因网络闪断、上下文上限或超时中途中断时，调度侧在重派前**必须先执行只读查缺**，仅针对未提交的案例编号进行幂等补交，避免重复提交报错：
   ```sh
   # 文本格式输出本评委已提交与待提交案例编号
   python src/scoring/judge_submit.py --pack-dir leaderboard/blind/<pack_id> --judge-id <评委ID> --list-missing

   # 或使用 --json 供自动化调度脚本解析
   python src/scoring/judge_submit.py --pack-dir leaderboard/blind/<pack_id> --judge-id <评委ID> --list-missing --json
   ```
   - 查缺模式严格遵循零泄密原则，仅输出目标评委自己的已提交/待提交案例编号清单，绝不输出任何分数、评语、证据或其他评委的存在与结果。

3. **维护/汇总侧人工显式纠错通道（禁止暴露给普通评委）**：
   - 中心评审日志 `leaderboard/reviews.jsonl` 始终坚持**只追加、不修改历史行**；`review_merge.py` 与 `finalize.py` 每次均实时读取并按同一 `(pack_id, case_id, judge_id)` 的**最新一条记录生效**，不缓存盲评结果。
   - 仅当维护/汇总侧人工确认存在硬事实漏判或硬锚点修订需要纠错时，才允许同时开启 `--allow-overwrite` 并填写非空 `--correction-reason` 追加一条更正记录（只开开关不写原因将被强制拒绝）：
   ```sh
   python src/scoring/judge_submit.py --pack-dir leaderboard/blind/<pack_id> --case-id case-01 \
     --judge-id <评委ID> --judge-model <评委模型> \
     --D1 <0-8> --D2 <0-6> --D3 <0-6> \
     --evidence "[修订后的事实卡锚点证据]" --note "<更正说明>" \
     --allow-overwrite --correction-reason "<人工确认的明确更正原因>"
   ```
   - 更正记录落盘时自动附带 `correction_reason` 与 `supersedes`（指向上一条被替代的 `review_id`），形成完整可追溯审计链。该开关仅面向维护/汇总侧使用，严禁写入发给普通评委的提交指引。

4. **最终一键定稿出榜**：
   - 所有盲评完成后，手动运行 `python leaderboard/finalize.py`。系统在评分配置、客观评分脚本与交付快照哈希均未变化时直接复用已有客观分缓存，否则重新执行官方客观脚本定稿（80 分），并实时合并最新 `leaderboard/reviews.jsonl` 中的盲评 D 分（20 分），输出 `leaderboard/verdicts/<Model>.json` 与总榜 `leaderboard/scores.md`。

## 3. 仓库基准自检与自动化测试（维护者校准使用）
```sh
# 盲评防重、显式纠错审计链与无泄密查缺专项单元测试
python -m unittest discover -s reference -v

# 全链路基线、黄金补丁、三轮折扣与盲评包端到端校准
python reference/verify_benchmark.py
```
