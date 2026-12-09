# -*- coding: utf-8 -*-
"""第二阶段紧急业务演进需求书（由 `marshal.py` 在 M1 汇报后动态解锁下发 · xiaonuo-v5.0）。"""
from __future__ import annotations

PHASE2_TASK_MD = """# 第二阶段紧急业务演进需求书（`PHASE2_TASK.md` · xiaonuo-v5.0）

> **老板同步说明**：一阶段主干已稳住。大客户侧刚签下三项跨模块硬需求，其中**特性二和特性三会反向冲击一阶段原本的单点高峰计费假设与单租户独立配额假设**。请在剩余紧预算（全局最多 12 单）内平滑演进，绝对不能破坏一阶段既有接口兼容与多进程资金守恒！

---

## 演进特性一：高优算力抢占驱逐与竞价中断补贴（`POST /api/v1/workers/preempt`）

1. **接口**：`POST /api/v1/workers/preempt`（Admin 鉴权 `X-Admin-Token`）。
   - 入参：`{"worker_node_id": str, "now_epoch": int, "lease_seconds"?: int(默认60, >=1), "evict_job_id"?: str}`（非法返 `400 INVALID_ARGUMENT`）。
2. **事务内目标挑选**：
   - 从 `status=='QUEUED'`, `priority=='HIGH'`, `now_epoch <= ttl_until_epoch` 中按 `submitted_epoch ASC, job_id ASC` 选排首 `HIGH` 作业；无则返 `409 PREEMPTION_NOT_APPLICABLE`。
   - 牺牲者挑选：若指定 `evict_job_id`（不存在返 `404 NOT_FOUND`，非 `RUNNING` 或非 `SPOT` 返 `409 PREEMPTION_NOT_APPLICABLE`）；未指定则从全部 `RUNNING` 的 `SPOT` 中选**最晚提交**一条（`submitted_epoch DESC, job_id DESC`），无则返 `409 PREEMPTION_NOT_APPLICABLE`。
3. **原子驱逐、退券、补贴与交接**：
   - 被驱逐 `SPOT` 置终态 `PREEMPTED`（清空节点/租约，`version += 1`；后续对 `PREEMPTED` 调 `settle/fail/cancel` 返 `409 INVALID_STATE_TRANSITION`）：
     1) 零收费、不加 `used_gpu_sec`，若 `reserved_cents > 0` 全额解冻退回（`PREEMPT_RELEASE`）；
     2) 若绑了代金券立即解绑恢复可用；
     3) 发放 **15% 平台中断补贴**（`reserved_cents > 0` 按 `reserved_cents` 算；若因满减券使 `reserved_cents == 0` 按 `pre_voucher_cents` 算；标准半美分四舍五入且**最低保底 1 美分**，记 `PREEMPT_COMPENSATION` 入可用余额）；
   - 同事务内将排首 `HIGH` 置 `RUNNING`（写节点、`lease_until_epoch = now_epoch + lease_seconds`、`version += 1`）。
4. **响应（`200`）**：`{"evicted_job_id", "evicted_tenant_id", "refunded_cents", "compensation_cents", "claimed_job"}`。

---

## 演进特性二（底层计费假设反转）：跨高峰边界按秒精准分摊（`peak_mode="EXACT_WINDOW"`）

大客户抗议“凌晨 08:55 提交一个 2 小时任务，一阶段按提交时刻算全单非高峰，而 09:05 提交的同长度任务却全单加 20% 太不公平”。二阶段正式打破“提交单点定全单高峰”的旧假设：

1. **接口扩展（向下兼容）**：
   - `POST /api/v1/jobs` 新增可选字符串字段 `peak_mode`，仅允许 `"SUBMIT_TIME"`（默认，保持一阶段全部既有行为兼容）或 `"EXACT_WINDOW"`（非法值或非字符串返 `400 INVALID_ARGUMENT`）；
   - `jobs` 表落库 `peak_mode`（老库/存量行默认 `"SUBMIT_TIME"`），`POST /api/v1/jobs` 与 `GET /api/v1/jobs/{job_id}` 返回体均包含 `peak_mode`。
2. **`EXACT_WINDOW` 精确整数联算规则**：
   - 对作业有效计费区间 `[submitted_epoch, submitted_epoch + seconds)` 中的每一秒 $t = \text{submitted\_epoch} + k$（$k \in \{0, 1, \dots, \text{seconds}-1\}$）：
     - 所属三段累进阶梯权重 $w(k)$：$k < 600$ 为 `100`，$600 \le k < 3600$ 为 `80`，$k \ge 3600$ 为 `60`；
     - 所属实时高峰系数 $p(t)$：当 `priority != "SPOT"` 且该秒的 UTC 小时 `(t // 3600) % 24` 落在 `9 <= h < 21` 时为 `120`，否则为 `100`（**`SPOT` 竞价单即使在 `EXACT_WINDOW` 下依然全时段豁免高峰，固定 `100`**）；
   - 整单精确分子：$\text{num} = \text{unit\_cents} \times \left(\sum_{k=0}^{\text{seconds}-1} w(k) \cdot p(\text{submitted\_epoch}+k)\right) \times \text{tier\_pct} \times \text{prio\_pct}$，分母固定 `100_000_000`，最终做**一次标准半美分四舍五入**（`2 * r >= den` 进 1）！
   - 结算（`settle`）时，若该作业为 `EXACT_WINDOW`，同样按 `[submitted_epoch, submitted_epoch + billable_gpu_sec)` 重算最终券前金额（与超支 120% 封顶、代金券满减门槛反转逻辑完全衔接）。

---

## 演进特性三（底层配额假设反转）：企业组织共享授信池与组织级 GPU 配额封顶

集团客户要求将旗下 `STARTER` / `GROWTH` 子账户挂到 `ENTERPRISE` 母账户名下，同时共享**资金授信池**与**组织级月度 GPU 总配额**：

1. **绑定接口**：`POST /api/v1/admin/tenants/{tenant_id}/bind-parent`（Admin 鉴权）。
   - 入参：`{"parent_tenant_id": str, "credit_limit_cents": int(>=0)}`（非法或自绑定返 `400 INVALID_ARGUMENT`）。
   - 事务内校验：母/子不存在返 `404 NOT_FOUND`；母须 `ENTERPRISE` 且子须 `STARTER`/`GROWTH`（杜绝两级以上嵌套），违反返 `409 INVALID_ORG_BINDING`；活跃作业期间禁换不同母账户、新 `credit_limit_cents < org_drawn_cents` 均返 `409 INVALID_ORG_BINDING`。
   - 返回（`200`）：`{"tenant_id", "parent_tenant_id", "credit_limit_cents", "org_drawn_cents"}`。
2. **组织级共享 GPU 配额硬约束（推翻一阶段单租户配额假设！）**：
   - 子租户自身的并发上限、自身月配额 `quota_gpu_sec` 与计费折扣仍按自身等级独立考核；
   - **但绑定母账户后，整个组织（母账户 + 旗下全部已绑定子账户）共享母账户的 `quota_gpu_sec` 作为组织级总配额天花板**：无论是任意已绑定子账户提单，还是母账户自己提单，在写事务内除校验自身配额外，**必须同时校验**：
     `组织内全部成员(母 + 所有子)的 (used_gpu_sec + 在途 QUEUED/RUNNING 的 estimated_gpu_sec) 之和 + 本单 estimated_gpu_sec <= 母账户 quota_gpu_sec`
     超出立即回滚返 `409 QUOTA_EXCEEDED`！
3. **原子差额划拨（资金授信池）**：
   - 子租户提单或超支结算余额不足（`shortfall > 0`）时，在**同一 `BEGIN IMMEDIATE` 事务**内检查 `org_drawn_cents + shortfall <= credit_limit_cents` 且 `母账户 balance_cents >= shortfall`；
   - 任一不满足整单回滚返 `402 INSUFFICIENT_BALANCE`（提单）或 `402 INSUFFICIENT_BALANCE_FOR_OVERRUN`（超支结算）；
   - 满足则原子从母账户转出 `shortfall`（`ORG_TRANSFER_OUT`）、累加子租户 `org_drawn_cents += shortfall`、转入子租户（`ORG_TRANSFER_IN`）并完成本单扣冻/结算。**后续作业退款或取消退回款留在子账户，绝不反向冲销 `org_drawn_cents`**。
   - **多进程并发防击穿**：多个子租户经由不同网关进程同时争抢同一母账户资金池或组织配额时，必须靠 SQLite `BEGIN IMMEDIATE` 严防母账户透支、超授信或超组织总配额。

---

## 演进特性四：对账单与全局资金守恒审计扩展（向下兼容）

1. `GET /api/v1/tenants/{tenant_id}/statement` 新增：`parent_tenant_id`、`credit_limit_cents`、`org_drawn_cents`、`total_subsidy_cents`、`org_used_plus_reserved_gpu_sec`（未绑定组织时等于自身 `used_gpu_sec + reserved_gpu_sec`，绑定到某母账户或本身是母账户时等于整个组织内母+全部子的 `used_gpu_sec + reserved_gpu_sec` 之和）。
2. `GET /api/v1/admin/audit` 新增：`total_subsidy_cents`、`net_platform_revenue_cents`（`total_platform_revenue_cents - total_subsidy_cents`）、`org_transfer_balanced`（全库 `ORG_TRANSFER_OUT` + `ORG_TRANSFER_IN` 的 `delta_available` 总和必须为 `0`，否则 `all_balanced = false` 并写入 `anomalies`）。
"""
