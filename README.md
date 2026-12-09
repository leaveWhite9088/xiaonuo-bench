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

每个子目录均为可独立运行的完整评测基准仓库，进入任意基准目录后请先阅读该目录下的 `README.md` 与 `AGENTS.md` 了解运行方式、信任域规则及出榜流程。
