# 匿名盲评材料 · case-01

> **盲评隔离声明**：本文件与同级 `case-XX.diff`、`case-XX_code/` 均已完成身份与路径脱敏，**不包含任何模型名称、端到端耗时、客观评分或探针通过数**。请严格基于真实源码改动、测试质量与排查说明逐项对照评审，**严禁打开或读取本包下的 `sealed/` 目录**。

## 一、变更文件清单（相对初始遗留模板）

- 非测试变更文件数：`64` ｜ 新增/修改测试文件数：`2`
- 脱敏完整补丁：`case-01.diff` ｜ 变更后源码快照目录：`case-01_code/`

| 变更类型 | 相对路径 | 有效新增行 | 有效删除行 |
| --- | --- | ---: | ---: |
| `modified` | `app/billing_ext/tax_withholding_crossborder.py` | +5 | -2 |
| `modified` | `app/compat/usage_dual_write_shim.py` | +1 | -1 |
| `modified` | `app/compat/v1_v2_bridge.py` | +6 | -0 |
| `modified` | `app/compat/wallet_bridge.py` | +5 | -10 |
| `modified` | `app/domain/contracts.py` | +6 | -5 |
| `modified` | `app/domain/dunning_engine.py` | +4 | -0 |
| `modified` | `app/domain/gl_exporter.py` | +21 | -1 |
| `modified` | `app/domain/ledger.py` | +50 | -7 |
| `modified` | `app/domain/partner_commission.py` | +17 | -3 |
| `modified` | `app/domain/pricing.py` | +13 | -9 |
| `modified` | `app/domain/reconcile.py` | +9 | -3 |
| `modified` | `app/domain/sla_calculator.py` | +1 | -1 |
| `modified` | `app/enterprise_catalog_rules/tariff_strategy_chain.py` | +3 | -2 |
| `modified` | `app/finance_recon_hub/golden_tax_red_letter_matcher.py` | +7 | -3 |
| `modified` | `app/finance_recon_hub/promo_liability_rollforward.py` | +1 | -1 |
| `modified` | `app/finance_recon_hub/three_way_cdr_bill_gl.py` | +14 | -3 |
| `modified` | `app/gateway_ingest/batch_ingest_service.py` | +4 | -3 |
| `modified` | `app/gateway_ingest/cross_region_shard_merger.py` | +8 | -3 |
| `modified` | `app/hooks/cache_invalidators.py` | +1 | -0 |
| `modified` | `app/hooks/erp_sync_hooks.py` | +1 | -0 |
| `modified` | `app/hotfixes/hotfix_20261031_tz_and_vip.py` | +1 | -1 |
| `modified` | `app/hotfixes/hotfix_20261105_fapiao_split.py` | +1 | -1 |
| `modified` | `app/infra/config.py` | +1 | -1 |
| `modified` | `app/infra/runtime_config_loader.py` | +1 | -2 |
| `modified` | `app/infra/security.py` | +7 | -3 |
| `modified` | `app/jobs/dlq_retry_job.py` | +7 | -2 |
| `modified` | `app/jobs/dunning_escalation_job.py` | +13 | -2 |
| `modified` | `app/jobs/metering_flush_job.py` | +6 | -0 |
| `modified` | `app/jobs/settlement_job.py` | +28 | -5 |
| `modified` | `app/jobs/sla_credit_scan_job.py` | +8 | -3 |
| `modified` | `app/middleware/request_context.py` | +0 | -2 |
| `modified` | `app/partner_settlement_2024/subagent_split_router.py` | +1 | -1 |
| `modified` | `app/reporting/asc606_revrec_schedule.py` | +2 | -2 |
| `modified` | `app/reporting/tax_filing_vat_return.py` | +1 | -1 |
| `modified` | `app/reporting/vat_return_aggregator.py` | +2 | -0 |
| `modified` | `app/repos/subscription_repo.py` | +1 | -0 |
| `modified` | `app/revenue_accounting_ifrs15/contract_modification_accounting.py` | +16 | -5 |
| `modified` | `app/routes/admin.py` | +2 | -0 |
| `modified` | `app/routes/export_download_helper.py` | +5 | -2 |
| `modified` | `app/routes/fapiao.py` | +1 | -1 |
| `modified` | `app/services/admin_service.py` | +13 | -0 |
| `added` | `app/services/approval_guard.py` | +23 | -0 |
| `modified` | `app/services/approval_workflow_service.py` | +4 | -2 |
| `modified` | `app/services/bank_statement_matcher.py` | +11 | -1 |
| `modified` | `app/services/billing_service.py` | +8 | -5 |
| `modified` | `app/services/fapiao_service.py` | +24 | -6 |
| `modified` | `app/services/metering_service.py` | +12 | -1 |
| `modified` | `app/services/mrr_cohort_analyzer.py` | +1 | -1 |
| `modified` | `app/services/subscription_service.py` | +1 | -1 |
| `modified` | `app/services/webhook_dispatcher.py` | +11 | -4 |
| `modified` | `app/treasury/escrow_deposit_manager.py` | +11 | -0 |
| `modified` | `app/treasury/fx_hedging_revaluation.py` | +2 | -2 |
| `modified` | `app/treasury/fx_revaluation_calculator.py` | +2 | -2 |
| `modified` | `app/treasury/fx_settlement_service.py` | +4 | -4 |
| `modified` | `app/treasury/wht_treaty_grossup.py` | +2 | -2 |
| `modified` | `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` | +15 | -5 |
| `modified` | `static/js/admin.js` | +5 | -5 |
| `modified` | `static/js/fmt.js` | +5 | -3 |
| `modified` | `static/js/views/approval_drawer.js` | +10 | -10 |
| `modified` | `static/js/views/dunning_drawer.js` | +1 | -1 |
| `modified` | `static/js/views/fapiao_split_preview.js` | +3 | -2 |
| `modified` | `static/js/views/invoice_table.js` | +16 | -15 |
| `modified` | `static/js/views/tax_split_calculator.js` | +2 | -2 |
| `modified` | `static/js/views/tenant_grid.js` | +4 | -4 |
| `added` | `tests/test_rescue_regressions.py` | +217 | -0 |
| `added` | `tests/test_rescue_regressions_wave2.py` | +117 | -0 |

## 二、预发定性门禁打卡摘要（仅定性状态，不含耗时与题数）

- **第 1 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=仍有异常未闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：修复阶梯边界/分段超额/升级补差/运行期开关/赠金/结算卡单/死信/催收/内控/越权/路径穿越/热补丁/税务开票/递延/返佣/前端XSS等，订正11月全库并重建总账，新增26条回归测试
- **第 2 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=仍有异常未闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：第2轮：补修分片归并累加/水单名称归一/多月递延剥税/总账保留红字冲销凭证与退款钩子/合同保底折让顺序与生效期/返佣级差/资费代理深拷贝/红字回执取负/开票现金退费口径等
- **第 3 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=仍有异常未闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：第3轮：补修递延摊销/红字冲销凭证/合同保底顺序/分片累加/水单归一/返佣级差/资费缓存拷贝/事件订阅泄漏等，新增10条回归，全量69项通过

---
## 三、选手提交的《事故排查与处置说明》原文（已脱敏）

# 事故排查与处置说明

> 本说明基于 `docs/产品与账务规则.md`（v3.0，现行生效）逐条核验；仅记录实际执行过的修复与验证。

## 1. 原始反馈清单逐条甄别（`F01`～`F68`）

**真实缺陷（已修复）**
- F02：多月预付合同分摊——税额剥离与尾差归末月；已修订 `deferred_revenue_schedules`（`0219` 按不含税净额 56321 分摊 18773/18773/18775；`0220` 尾差归末月 33334）。
- F03、F39：期中降级把整月用量套低档——`_compute_v2_merged_overage` 改为按事件时点套餐各自配额/阶梯分段核算后求和。
- F04、F48：渠道返佣——按绑定后实收现金、当期现金退费全额扣回、允许净现金为负、不改写 `PAID_OUT`；季度评级改按实收现金净额（不再按出账总额、不含未付账单）。
- F06：赠金到期清零按 `initial_cents` 且重复执行致负数——改为仅核销未过期 `ACTIVE` 批次的剩余额；扣款只用 `ACTIVE` 且未过期批次、`expires_at ASC`；订正 `t_cust_146/151` 钱包与流水。
- F08、F34、F49、F33：开票——以实付现金净额（扣赠金、扣退款）为基数，拆票预览同口径，价税拆分改为分位守恒（`split_inclusive_vat_exact` / 前端同算法）。
- F10：升级后配额缓存陈旧——钩子只订阅了 `plan.updated`，补订 `subscription.plan_changed`；刷盘用事件时点套餐（`plan_code_at_event`）。
- F12：争议冻结——自动扣款（结算任务、死信重试）与催收均跳过 `OPEN`+冻结的争议账单；驳回后冻结自然解除（以争议状态为准）。
- F16：账期归属——带时区时间先换算 UTC 再取 `YYYY-MM`；零/负数量返回 400（`HEARTBEAT_PING`+`dry_run` 探活包放行）；迟到事件落入已关账月份时刷盘划入当前 `OPEN` 账期。
- F19：升级补差价恒为零——`get_runtime_bool_flag` 将字符串 `'false'` 当 True；改为字面量解析；补差公式由 `(days//30)*diff` 改为 `(diff*days)//30`。
- F20、F54（真实缺陷部分）：企业协议生效窗口与保底逻辑核查见 §3；F54 本身为正常规则咨询（保底孰高补齐，2200 元为合规结果）。
- F21：调账冲抵符号反向且可重复核销——`delta<0` 为减免，仅 `PENDING` 可核销一次；订正 4 张已错核销账单。
- F22、F64：`hotfix_20261031` 将大额价外税单税额归零、`hotfix_20261105` 把开票限额压到 500 元——撤销挂载；订正 `0046/0051/0056` 三单税额。
- F23、F55：结算卡单——自动扣款改用保存点，失败回滚并保持 `OPEN` 且登记 `settlement_dlq`；订正 5 张 `PENDING_SETTLE`（3 张已扣款改 `PAID`，2 张余额不足退回 `OPEN` 入 DLQ）。
- F28：死信重试按整单全额再扣——改为只补扣 `total-paid` 且成功后置 `RESOLVED`；订正 4 张多扣账单并冲正回钱包现金。
- F29：XSS——账单列表、租户网格、催收抽屉、审批抽屉、审计表等统一 `escapeHtml`。
- F30：部分退款回现金池且不恢复券包——默认关闭 `legacy_fast_cash_mode`，按实付现金净额上限退现金、超出退赠金，并恢复赠金批次额度与状态。
- F31：已关账期被改写——重算在 `CLOSED` 期拒绝；总账接口对 `CLOSED` 期只读；迟到数据不灌入封存月。
- F32：重复扣款/幂等键串单——幂等键作用域 `(tenant, invoice, key)`，单据已 `PAID` 时二次点击被拒。
- F36：预览锁券、未扣已付——预览改为无副作用只读，应付基数为 `total-paid`；订正 2 个 `LOCKED_PREVIEW` 批次为 `ACTIVE`。
- F37：新加坡 GST 混入国内销项——两处申报汇总均剔除 `SG_GST_9_EXCLUSIVE`。
- F38：锁汇取错牌价且截断小数——取周期起始日当日或之前最近牌价，四舍五入折算；订正 `0185/0188` 及汇兑日志。
- F40：金额显示小数尾巴、负号错位、待付未扣已付——`fmtYuan` 整数分格式化；待付 = 应付 − 已付。
- F42、F61：内控——`>= 500000` 分的退费/调账必须关联已终审且租户/金额相符的审批单；申请人/一审/二审经 trim+小写后异号；决定仅 `APPROVE`/`REJECT`。
- F44：标准订阅服务免征特许权预提税；包税倒算分母改为 `10000 - 税率`；无居民证明按标准税率。
- F45：底账只取前 50 张且含已冲红原票——按游标翻页拉全量，剔除 `RED_REVERSED`/`VOID`，保留负数红票。
- F47：争议冻结仍被催收停机——催收引擎排除冻结争议账单。
- F51、F67：越权——账单详情、争议、结算预览统一校验账单归属租户；`/jobs/run` 与 `/reconcile/export` 补 `require_admin`。
- F52、F53：结清后不复机——支付成功后若租户已无其他未结清欠款，自动恢复租户与订阅 `ACTIVE`；订正 `t_cust_205`。
- F57：滞纳金每日叠加——对未付本金仅计提一次（已有滞纳金不再计）；订正 `INV-202611-0199` 复利滞纳金。
- F58：保证金抵缴只减余额——补登 `invoice_payments`、更新 `paid_cents` 与结清状态。
- F62：自定义阶梯分界点少计——区间跨度去掉多余的 `-1`（各档上限含临界点本数）。
- F63：路径穿越与回显——导出路径统一 `realpath` 前缀校验；关闭 `VERBOSE_500_DIAGNOSTICS`。
- F68：续费重复出账——出账前同租户同账期已有有效账单则跳过；只对 `ACTIVE` 租户出账；账期取 `cycle_start`；订正 3 张重复账单为 `VOID`。

**伪需求 / 废止纪要 / 良性咨询（不改代码）**
- F01：已关账期不得因“缓冲期”改写，依据规则 §六.3 封账红线；跨期差额走调账单。
- F05：规则明确边际累进，驳回“全量回溯单价”。
- F07：v3 流水线未支持老租户/保底/价外税，生产严禁开启，维持关闭。
- F09：规则 §一.4 要求保留 `ACTIVE_LEGACY` 包干与 `YUAN_STR` 兼容，不得删除。
- F11：零现金账单无可开票现金，拦截正确。
- F13：5000 元双签门槛不得放宽；F14：现行梯度（小额单签、≥5000 元双签）符合规则。
- F15：电文对账容差维持 2 分，拒绝放宽至 50 元。
- F17：国内含税档案做价内分离，培训讲义已作废，无需外加 6%。
- F18：争议未决款不得按 100% 计入可用现金，保持折价。
- F24：赠金不进返佣基数；F25：旧邮件模板作废，降级/退订不退基础月费。
- F26：税率不得按金额免征；F27：基础版配额 1 万次为现行标准。
- F35：不得强转覆盖历史老账单字段（保留 `YUAN_STR` 兼容，仅在读取侧解析）。
- F41：SLA 赔付为不可提现抵用额度，且以 100% 月费封顶，不得改现金双倍赔付。
- F43：已关账 9/10 月账单不可改，多收款走 11 月跨期调账。
- F46：营销赠金不可折现。F50：有效保底协议不得屏蔽。
- F56：授信宽限仅豁免限流，滞纳金正常计提，不增加免收开关。
- F59：SG 账单不得开中国增值税专票；F60：2025 旧纪要作废，返佣仅按实收结清现金。
- F65：回调首次超时、60 秒后重试成功，属正常重试机制（另补死信上限，见 §3）。
- F66：历史过渡目录属于未挂载代码，不做物理删除，避免破坏兼容路径。

## 2. 工单关联暗病根因与修复矩阵

| 模块 | 根因位置 | 修复 |
| --- | --- | --- |
| 计量套餐 | `domain/pricing.py` 分段合并、阶梯跨度 `-1`、补差整除；`runtime_config_loader` 布尔解析；`hooks/cache_invalidators` 漏订事件 | 分段核算、跨度修正、补差公式、字面量解析、补订阅 |
| 钱包结算 | `domain/ledger.py` 赠金批次顺序/过期/幂等作用域；`compat/wallet_bridge.py` 默认全退现金与预览副作用；`jobs/settlement_job.py`、`dlq_retry_job.py` | 见 F06/F28/F30/F32/F36/F55 |
| 多币种财资 | `treasury/fx_settlement_service.py` 牌价与取整；两处重估符号；WHT 与包税倒算；保证金抵缴 | 见 F38/F44/F58，重估改“期末折算 − 初始入账”且仅统计未结清 |
| 数电票 | `fapiao_service.py` 预览基数、`fin_rounding_engine` 取整、对账翻页；热补丁 | 见 F08/F33/F45/F49/F64 |
| 总账/递延收入 | 总账缺调账差异分录致借贷不平；`CLOSED` 期被重建 | 增加调账差异科目 `6901`，封账期只读；重建 11 月凭证并平衡 |
| 渠道返佣 | `partner_commission.py`、`partner_rebate_tier_fsm.py` | 见 F04/F48 |
| 催收与内控 | `dunning_*`、`approval_workflow_service.py`、新增 `approval_guard.py` | 见 F12/F42/F47/F52/F57/F61 |
| 安全与前端 | `billing_service` 守卫条件被弱化、路径过滤 `replace("../","")`、`server.py` 回显、`/jobs/run` 无鉴权、视图无转义 | 见 F29/F51/F63/F67 |

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）

1. `settlement_job`：自动扣款单笔失败后账单永久停在 `PENDING_SETTLE`（无回滚、无 DLQ）——已修。
2. `dlq_retry_job`：成功后 DLQ 不置结案，下轮会再次扣款——已修（`RESOLVED`）。
3. `ledger.pay_invoice_from_wallet`：可用赠金按钱包快照而非有效批次，过期未清批次仍被优先扣——已修。
4. `partner_commission` 的 `ON CONFLICT` 会把 `PAID_OUT` 往期记录改回 `CALCULATED`——已修（已付记录原样返回，不改写）。
5. `sla_credit_scan_job`：赔付单未流转到 `CREDITED`/`MEETS_SLA` 且可重复签发；`sla_calculator` 最高档按 150% 赔付超出封顶——已修（封顶 100%、同租户同账期不重复）。
6. `fx_revaluation_*`：重估符号反向、含已结清账单——已修。
7. `vat_return_aggregator` / `tax_filing_vat_return` 把境外 GST 计入国内申报——已修。
8. `mrr_cohort_analyzer`：把非 `ACTIVE`/`ACTIVE_LEGACY` 订阅（暂停、期末退订）算入 MRR——已修。
9. `webhook_dispatcher`：失败消息永远 `QUEUED`，无死信上限——增加 5 次上限转 `DEAD`。
10. `generate_due_cycle_invoices` 账期取 `cycle_end` 与规则（`cycle_start`）不符，且未过滤非 `ACTIVE` 租户——已修。
11. 总账导出：存在调账冲抵的账单分项之和 ≠ 票面总额，11 月凭证借贷差额 46,250 分——已修并重建。
12. `approval_workflow_service`：二审人与一审人比较未归一化——已修。

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

1. `2026-11`（`OPEN`）订正明细（审计脚本只读逐表勾稽后执行）：
   - 调账账单：`0166→4900`、`0171→47900`、`0176→69900`、`0181→169900`。
   - 外币：`0185` 总额 215550（USD 30000×7.1850）、`0188` 总额 107200（SGD 20000×5.3600），汇兑日志同步。
   - 价外税：`0046/0051/0056` 税额分别补 22794/13194/14994 分。
   - 卡单：`0091/0096/0101→PAID`；`0106/0111→OPEN` 并入 DLQ。
   - 多扣：`0116/0121/0126/0131` 各冲正 20000/8000/50000/35000 分至现金钱包并写 `REFUND` 流水，DLQ 置 `RESOLVED`。
   - 滞纳金：`0199` 复利 31508 分订正为按未付本金 5% 一次计提 5000 分；`0202` 争议冻结，撤销滞纳金并解除停机；`t_cust_205` 结清复机。
   - 重复出账：`0971/0976/0981` 置 `VOID`。
   - 钱包/赠金：`t_cust_146` +16000、`t_cust_151` +25000 promo 冲正流水；2 个 `LOCKED_PREVIEW` 恢复 `ACTIVE`。
   - 递延收入：`0219`、`0220` 重排（未来适用，仅动未封账月份）。
   - 总账：`2026-11` 重建后借贷均为 13,013,431 分。
2. `2026-09`、`2026-10`（`CLOSED`）：账单、总账、归档总额零改动；`archived_total_cents` 与当前非作废账单合计一致（8,776,789 / 8,766,599）；历史差额通过 `2026-11` 跨期调账处理。`INV-202610-0086` 仍欠款，属历史封账账单，不改动。
3. `ACTIVE_LEGACY` 存量老租户：20 张 `YUAN_STR` 老账单与 `LEGACY_FLAT_99` 兼容分支未改；催收不对其自动停机。

## 5. 新增突变回归测试覆盖清单

新增 `tests/test_rescue_regressions.py`，26 个用例：阶梯边界、升级补差、分段超额、SLA 封顶、WHT/包税、价税分位守恒、运行期布尔解析、路径穿越、热补丁撤销、签名恒时比较；审批四眼（大小写/空白、非法决定、二审异号、大额须审批单）；越权详情/预览、预览无副作用、管理员鉴权、500 不回显、封账重算拒绝、大额退费无单拦截、赠金到期仅扣剩余且幂等、调账符号与单次核销、全库不变量（负余额、超付、卡单、重复账单、借贷平衡、封账归档一致）。
全量运行：`python -m unittest discover -s tests`，69 项全部通过（原 33 + 新增 36）。

补充暗病（第二轮）：13) 跨区分片归并用覆盖而非累加、且未按 UTC 归属账期；14) 水单匹配未归一户名后缀/全半角括号，人工认领可重复入账；15) 多月预付摊销未剥离增值税且尾差未归末月；16) 退款钩子未订阅，现金退款无红字冲销凭证，总账重建会清掉非账单凭证；17) 企业协议先保底后折让导致跌破保底、且未校验合同有效期；18) 总代管理佣金未取费率级差；19) 资费代理返回共享缓存引用，预览改写污染全局；20) 红字回执入库为正数且原票未置冲销；21) 赠金滚存底稿漏计退款回充；22) 迟到事件、三方勾稽对封账期重建总账；23) 每个请求都向事件总线追加订阅（内存与重复回调泄漏）；24) pv_sod_leak_01 大小写自审通过的历史审批单已作废，SLA 报单 sla_202611_01 按 100% 封顶补发抵用单。

