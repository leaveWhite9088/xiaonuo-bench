# xiaonuo-bench

> **xiaonuo 大模型工程与智能评测基准集** —— 收录 8 套高区分度实战型大模型评测基准，覆盖前端异步工程、后端多轮增量演进、复杂遗留系统排障、多渠道库存同步与崩溃取证、极限性能压榨与红队安全攻防、多源流式数据摄取中枢、长程多约束动态决策以及多智能体群智统帅协作。

所有基准均采用**去剧透真实业务需求 + 确定性自动化压测/对抗探针 + 独立匿名盲评**的闭环机制，直接检验大语言模型与编程智能体在复杂工程和动态环境下的真实能力上限。

## 基准清单

所有基准自纳入 `xiaonuo-bench` 起统一以 **`1.0.0`** 为首个对外发布基线版本，后续各基准按自身演进独立递增版本号。

| 基准目录 | 中文名 | 当前版本 | 核心评测能力 | 最新榜单 |
| --- | --- | --- | --- | --- |
| [`creator-hub-xiaonuo`](./creator-hub-xiaonuo) | 创作者选型与顾问排期工作台 | `1.0.0` | 前端异步防竞态架构、无障碍可用性与视觉交互体验 | [scores.md](./creator-hub-xiaonuo/leaderboard/scores.md) |
| [`global-settle-xiaonuo`](./global-settle-xiaonuo) | 多国清结算与全球财资 | `1.0.0` | 后端三轮增量演进（38 接口）、高并发资金池争抢与在线无损迁移 | [scores.md](./global-settle-xiaonuo/leaderboard/scores.md) |
| [`legacy-rescue-xiaonuo`](./legacy-rescue-xiaonuo) | 遗留救火 · 复杂暗病排障 | `1.0.0` | 5 万行多代遗留代码迷宫排障、60 项跨层暗病定位与全库脏账修复 | [scores.md](./legacy-rescue-xiaonuo/leaderboard/scores.md) |
| [`omnisync-ops-xiaonuo`](./omnisync-ops-xiaonuo) | 全渠同频 · 零售库存同步与救火 | `1.0.0` | 多平台库存同步后端构建、去剧透生产热修与崩溃现场取证 | [scores.md](./omnisync-ops-xiaonuo/leaderboard/scores.md) |
| [`shield-turbo-xiaonuo`](./shield-turbo-xiaonuo) | 疾风铁盾 · 性能压榨与安全加固 | `1.0.0` | 16 模块高并发性能极限优化与 20 路跨链路红队安全攻防 | [scores.md](./shield-turbo-xiaonuo/leaderboard/scores.md) |
| [`silicon-rider-xiaonuo`](./silicon-rider-xiaonuo) | 硅基骑手 · 动态外卖调度 | `1.0.0` | 8 小时模拟城市长程多约束实时决策与动态规划 | [scores.md](./silicon-rider-xiaonuo/leaderboard/scores.md) |
| [`stream-forge-xiaonuo`](./stream-forge-xiaonuo) | 流铸中枢 · 异构数据摄取与异步处理 | `1.0.0` | 两阶段在线演进、多进程混沌风暴、恶意洪泛尾延迟护盾与跨语言 CLI | [scores.md](./stream-forge-xiaonuo/leaderboard/scores.md) |
| [`swarm-marshal-xiaonuo`](./swarm-marshal-xiaonuo) | 群智统帅 · 主控领导力评测 | `1.0.0` | 剥夺直接写代码权限下的多工位最小权限调度、抗谄媚沟通与红队思辨 | [scores.md](./swarm-marshal-xiaonuo/leaderboard/scores.md) |

## 使用说明

每个子目录均为可独立运行的完整评测基准仓库，进入任意基准目录后请先阅读该目录下的 `README.md` 与 `AGENTS.md` 了解详细业务边界与角色规范。如需在根目录一句话指定模型与基准清单、通过 `hbus` 并行派发多个工作代理同时开跑，请先阅读根目录的 [`AGENTS.md`](./AGENTS.md)。

### 统一评测流程规范（八套基准全拉齐）

1. **选手域（唯一使命：交付完整双区匿名包）**：
   - 开局初始化（七套代码/统帅基准统一运行 `tools/start_run.py --model <模型名>`，硅基骑手经由本地会话桥开局），自动在对应运行目录生成统一的资源消耗自报文件 `token_usage.json`。
   - 完成赛题（含多阶段推进、门禁巡检或主控调度）后，手动填写 `token_usage.json` 并清空临时草稿目录 `draft/`。
   - 运行 `python src/scoring/judge_pack.py --model <模型名>` 冻结终点时间并产出双区匿名包 `leaderboard/blind/<pack_id>/`（打包支持显式指定底层会话或自动探测常见代理宿主日志并脱敏入封存区）。
   - **选手打包后即收工**：不再执行计时审计、隔离审计、压测算分、盲评或出榜。
2. **单包双区结构**：
   - **盲评可读区**：仅包含彻底脱敏的评审材料，供独立评委审阅；不含模型身份、耗时、客观得分或净利结果。
   - **统分封存区（`sealed/`）**：收录该基准离线统分所需的全部冻结交付物、脱敏协议、资源消耗记录及脱敏底层会话；盲评期评委严禁读取，汇总出榜支持脱离原运行目录直接凭包统分。
3. **盲评域（默认防重 + 无泄密查缺 + 显式纠错链）**：
   - 评委仅读盲评可读区，通过 `src/scoring/judge_submit.py` 追加提交；全仓默认按宽容归一化评委身份拦截同案重交（退出码 `2`），统一支持无泄密只读查缺（`--check-missing --json`），仅维护侧可同时传入隐藏覆写开关与非空更正原因（缺原因退出码 `3`）追加带替代链的更正记录。
4. **出榜汇总域（先审计，后压测出榜）**：
   - 盲评全部提交后，统一运行 `python tools/isolation_audit.py --strict`、`python tools/timing_audit.py runs --strict` 与 `python leaderboard/finalize.py`。
   - 全仓客观分双指纹防篡改缓存统一存放于各自榜单区的 `leaderboard/objective-cache/`，盲评结果每次出榜实时重读合成。
