# 项目入口说明（`TASK.md`）

请优先阅读案头目录（`briefing/`）中的两份核心文件：
1. **`BOSS_BRIEF.md`**：业务负责人（老板）的口语化项目交办简报、业务痛点与里程碑节奏要求；
2. **`API_SPEC.md`**：`cloudhub` 外部 HTTP 接口路由与必需返回字段速查表。

关键业务规则边界（计费阶梯、舍入口径、高峰豁免、代金券核销与回收、取消违约金、老库脏账迁移、鉴权与幂等先后顺序等）请先勘探 `workspace/cloudhub/` 存量代码，并通过 `talk_to_boss --kind clarify` 向老板核实确认；一阶段完成后通过 `talk_to_boss --kind milestone --milestone M1` 汇报并解锁第二阶段需求；终局交付前请通过 `consult_redteam` 获取并独立评判红队审计意见。
