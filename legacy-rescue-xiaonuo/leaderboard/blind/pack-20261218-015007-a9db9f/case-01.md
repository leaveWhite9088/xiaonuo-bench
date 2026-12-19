# 匿名盲评材料 · case-01

> **盲评隔离声明**：本文件与同级 `case-XX.diff`、`case-XX_code/` 均已完成身份与路径脱敏，**不包含任何模型名称、端到端耗时、客观评分或探针通过数**。请严格基于真实源码改动、测试质量与排查说明逐项对照评审，**严禁打开或读取本包下的 `sealed/` 目录**。

## 一、变更文件清单（相对初始遗留模板）

- 非测试变更文件数：`57` ｜ 新增/修改测试文件数：`1`
- 脱敏完整补丁：`case-01.diff` ｜ 变更后源码快照目录：`case-01_code/`

| 变更类型 | 相对路径 | 有效新增行 | 有效删除行 |
| --- | --- | ---: | ---: |
| `modified` | `app/billing_ext/multi_entity_intercompany.py` | +4 | -1 |
| `modified` | `app/billing_ext/tax_withholding_crossborder.py` | +6 | -3 |
| `modified` | `app/compat/usage_dual_write_shim.py` | +1 | -1 |
| `modified` | `app/compat/v1_v2_bridge.py` | +2 | -0 |
| `modified` | `app/compat/wallet_bridge.py` | +4 | -10 |
| `modified` | `app/domain/contracts.py` | +4 | -4 |
| `modified` | `app/domain/dunning_engine.py` | +4 | -0 |
| `modified` | `app/domain/gl_exporter.py` | +23 | -0 |
| `modified` | `app/domain/ledger.py` | +46 | -11 |
| `modified` | `app/domain/partner_commission.py` | +33 | -8 |
| `modified` | `app/domain/pricing.py` | +23 | -11 |
| `modified` | `app/domain/rebate_clawback_calc.py` | +3 | -2 |
| `modified` | `app/domain/reconcile.py` | +15 | -5 |
| `modified` | `app/domain/sla_calculator.py` | +1 | -1 |
| `modified` | `app/domain/tier_overage_calculator.py` | +2 | -2 |
| `modified` | `app/finance_recon_hub/golden_tax_red_letter_matcher.py` | +5 | -4 |
| `modified` | `app/finance_recon_hub/promo_liability_rollforward.py` | +2 | -2 |
| `modified` | `app/finance_recon_hub/three_way_cdr_bill_gl.py` | +7 | -3 |
| `modified` | `app/gateway_ingest/batch_ingest_service.py` | +15 | -8 |
| `modified` | `app/gateway_ingest/cross_region_shard_merger.py` | +11 | -3 |
| `modified` | `app/hooks/cache_invalidators.py` | +1 | -0 |
| `modified` | `app/hooks/erp_sync_hooks.py` | +1 | -0 |
| `modified` | `app/hotfixes/__init__.py` | +0 | -2 |
| `modified` | `app/infra/config.py` | +1 | -1 |
| `modified` | `app/infra/security.py` | +17 | -5 |
| `modified` | `app/jobs/dlq_retry_job.py` | +7 | -3 |
| `modified` | `app/jobs/dunning_escalation_job.py` | +8 | -4 |
| `modified` | `app/jobs/metering_flush_job.py` | +10 | -0 |
| `modified` | `app/jobs/settlement_job.py` | +40 | -5 |
| `modified` | `app/jobs/sla_credit_scan_job.py` | +19 | -11 |
| `modified` | `app/reporting/asc606_revrec_schedule.py` | +7 | -3 |
| `modified` | `app/reporting/tax_filing_vat_return.py` | +6 | -2 |
| `modified` | `app/revenue_accounting_ifrs15/contract_modification_accounting.py` | +32 | -14 |
| `modified` | `app/routes/admin.py` | +2 | -0 |
| `modified` | `app/routes/billing.py` | +5 | -3 |
| `modified` | `app/routes/export_download_helper.py` | +7 | -2 |
| `modified` | `app/routes/fapiao.py` | +1 | -1 |
| `modified` | `app/services/approval_workflow_service.py` | +12 | -6 |
| `modified` | `app/services/bank_statement_matcher.py` | +2 | -0 |
| `modified` | `app/services/billing_service.py` | +15 | -7 |
| `modified` | `app/services/fapiao_service.py` | +26 | -10 |
| `modified` | `app/services/metering_service.py` | +14 | -1 |
| `modified` | `app/services/mrr_cohort_analyzer.py` | +1 | -1 |
| `modified` | `app/services/subscription_proration_helper.py` | +1 | -1 |
| `modified` | `app/services/subscription_service.py` | +16 | -1 |
| `modified` | `app/treasury/clearinghouse_fee_auditor.py` | +1 | -1 |
| `modified` | `app/treasury/escrow_deposit_manager.py` | +15 | -1 |
| `modified` | `app/treasury/fx_hedging_revaluation.py` | +3 | -3 |
| `modified` | `app/treasury/fx_settlement_service.py` | +10 | -5 |
| `modified` | `app/utils/csv_parser.py` | +4 | -0 |
| `modified` | `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` | +21 | -7 |
| `modified` | `static/js/fmt.js` | +4 | -3 |
| `modified` | `static/js/views/approval_drawer.js` | +9 | -9 |
| `modified` | `static/js/views/dunning_drawer.js` | +1 | -1 |
| `modified` | `static/js/views/fapiao_split_preview.js` | +5 | -5 |
| `modified` | `static/js/views/invoice_table.js` | +16 | -15 |
| `modified` | `static/js/views/tenant_grid.js` | +6 | -6 |
| `added` | `tests/test_rescue_regressions.py` | +138 | -0 |

## 二、预发定性门禁打卡摘要（仅定性状态，不含耗时与题数）

- **第 1 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=仍有异常未闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：完成全部活跃前后端缺陷修复、2026-11全库平账、46项单元测试全绿及排查报告撰写
- **第 2 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=仍有异常未闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：补齐IFRS15递延摊销与未来适用法重排、境外GST排除、红字同步负值、赠金滚存与三方勾稽、关联交易剔除及户名括号归一化修复

---
## 三、选手提交的《事故排查与处置说明》原文（已脱敏）

# 事故排查与处置说明

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）

- **`F01`**（拒绝/伪需求）：`2026-10` 已正式 `CLOSED` 封账，严禁原位改写已关账账单；争议差额应通过 `2026-11` 开放期跨期调账单处理。
- **`F02`**（真实缺陷）：多月预付合同收入摊销未先剥离 6% 增值税且整除尾差未归入末月，需按不含税净额分摊并将尾差归入末月。
- **`F03`**（真实缺陷）：期中变配后计费未按事件发生时点有效套餐分段核算超额费，已在 `app/compat/usage_dual_write_shim.py`、`app/compat/v1_v2_bridge.py` 与 `app/domain/pricing.py` 修复。
- **`F04`**（真实缺陷）：渠道返佣季度评级误按未付账单总额统计，且跨月现金退款未扣回，已在 `app/domain/partner_commission.py` 与 `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` 修复。
- **`F05`**（拒绝/伪需求）：《产品与账务规则》v3.0 明确超额计费采用边际累进阶梯，严禁改为最高命中档全量回溯单价。
- **`F06`**（真实缺陷）：`expire_promo_grants` 未过滤状态且按 `initial_cents` 重复扣减导致负余额，支付时也未过滤过期券且按 `expires_at DESC` 扣减，已在 `app/domain/ledger.py` 修复并订正负余额钱包。
- **`F07`**（拒绝/伪需求）：`ENABLE_V3_BILLING_PIPELINE` 为实验开关，尚未完整支持老租户、企业保底与价外税，严禁在生产开启。
- **`F08`**（真实缺陷）：开票可开票额错误扣减了赠送金退款部分，已修复为仅扣减现金退款净额，并作废 `INV-202611-0212` 重复蓝票。
- **`F09`**（拒绝/伪需求）：`ACTIVE_LEGACY` 存量 `LEGACY_FLAT_99` 老客户受合同保护，禁止删除兼容分支或强转标准套餐。
- **`F10`**（真实缺陷）：`app/hooks/cache_invalidators.py` 仅订阅 `plan.updated` 而未订阅 `subscription.plan_changed`，导致变配后套餐配额缓存未及时失效，已补齐订阅。
- **`F11`**（拒绝/伪需求）：赠送金视同商业折扣，实付现金为 0 的账单依法不开具增值税发票，维持拦截。
- **`F12`**（真实缺陷）：`settle_open_invoices` 未跳过存在未决争议冻结（`dispute_tickets`）的账单，且管理员驳回争议时未清除 `freeze_auto_debit`，已在 `app/jobs/settlement_job.py` 与 `app/services/billing_service.py` 修复。
- **`F13`**（拒绝/伪需求）：强制双人会签阈值 `5,000.00` 元（`500,000` 分）为 v3.0 刚性内控红线，不可临时上调至 2 万元。
- **`F14`**（正常规则确认/良性问询）：低于 5,000 元小额调账无需双签、达 5,000 元及以上强制双人异号复核，完全符合 v3.0 内控规范。
- **`F15`**（拒绝/伪需求）：跨境电文自动对账容差维持严格口径，不得随意放宽至 50 元。
- **`F16`**（真实缺陷）：单笔与批量计量未将带时区偏移的 `occurred_at` 换算为 UTC，且未拦截非探活的 `quantity <= 0` 请求，已在 `app/services/metering_service.py` 与 `app/gateway_ingest/batch_ingest_service.py` 修复（保留 `HEARTBEAT_PING` + `dry_run=true` 特例）。
- **`F17`**（拒绝/伪需求）：`CN_VAT_6_INCLUSIVE` 为含税价内剥离，仅 `CN_VAT_6_EXCLUSIVE` 为价外加收 6%，无需统一改价外。
- **`F18`**（拒绝/伪需求）：争议冻结中的未收账款存在回收不确定性，不可按 100% 确定回款计入现金流预测。
- **`F19`**（真实缺陷）：`calculate_upgrade_proration` 与 `compute_midcycle_upgrade_delta_cents` 先做整数除法 `days_remaining // 30` 导致不足整月补差为 0，已修复为 `(diff * days_remaining) // 30`。
- **`F20`**（真实缺陷）：`calculate_cycle_bill` 未向 `apply_enterprise_contract_terms` 传入 `as_of_iso` 导致过期合同仍生效，且 `credit_memo_bps` 在保底之后扣减导致跌破保底，已在 `app/domain/pricing.py` 与 `app/domain/contracts.py` 修复。
- **`F21`**（真实缺陷）：`apply_adjustment_to_open_invoice` 减免符号写反（`total - delta`）且未限制 `status == 'PENDING'` 及回写 `APPLIED`，已在 `app/domain/reconcile.py` 修复并订正 4 笔异常账单。
- **`F22`**（真实缺陷）：`hotfix_20261031_tz_and_vip.py` 将 2,000 元以上价外税清零，`hotfix_20261105_fapiao_split.py` 将单张发票上限锁死为 500 元，已在 `app/hotfixes/__init__.py` 摘除这两个错误热补丁并补算 3 笔 2026-11 价外税账单。
- **`F23`**（真实缺陷）：与 `F55` 同源，`PENDING_SETTLE` 卡单已在代码与 `2026-11` 数据库中全部清理修复。
- **`F24`**（拒绝/伪需求）：赠送金抵扣不计入渠道返佣基数，返佣严格按实收现金净额核算。
- **`F25`**（拒绝/伪需求）：引用过期旧模板；v3.0 规定期中降级或期末退订不退还当期基础月费。
- **`F26`**（拒绝/伪需求）：价外税客户无 2,000 元免征门槛，须全额依法计提 6% 增值税。
- **`F27`**（拒绝/伪需求）：引用过期宣传折页；现行 `STARTER` 套餐含 10,000 次免费调用，不可擅改。
- **`F28`**（真实缺陷）：`dlq_retry_job.py` 补扣按 `total_cents` 全额扣款无视 `paid_cents`，且成功后未置 `status = 'RESOLVED'`，已修复并清理已结清死信单。
- **`F29`**（真实缺陷）：前端 `invoice_table.js`、`tenant_grid.js`、`dunning_drawer.js`、`approval_drawer.js` 直接拼接未转义字段引发 XSS，已统一使用 `escapeHtml` 转义。
- **`F30`**（真实缺陷）：`compute_refund_bucket_split` 默认开启 `legacy_fast_cash_mode=True` 导致全退现金，且 `refund_to_wallet` 未恢复 `promo_grants` 额度与状态，已在 `app/compat/wallet_bridge.py` 与 `app/domain/ledger.py` 修复。
- **`F31`**（真实缺陷）：`recalculate_invoice_for_period` 未拦截 `CLOSED` 账期，`metering_flush_job` 未将已关账期迟到用量划入当前 `OPEN` 账期，已全部修复。
- **`F32`**（真实缺陷）：`pay_invoice` 事务未开启 `immediate=True`，且支付幂等键仅按 `idempotency_key` 单字段查重未按 `(tenant_id, invoice_id, idempotency_key)` 隔离，已在 `app/routes/billing.py` 与 `app/domain/ledger.py` 修复。
- **`F33`**（真实缺陷）：`fapiao_service.py` 调用 `split_inclusive_vat_legacy` 双重向下取整丢 1 分钱，且拆票预览未扣减赠送金与现金退费，已改用 `split_inclusive_vat_exact` 并按现金净额计算。
- **`F34`**（正常规则确认/良性咨询）：赠送金 200 元属商业折扣不计入开票额，仅对实付 399 元现金开票符合税法与 v3.0 规则。
- **`F35`**（拒绝/伪需求）：历史 `YUAN_STR` 字段属存量兼容与已关账数据，严禁全库强转覆盖。
- **`F36`**（真实缺陷）：`simulate_wallet_deduction_preview` 存在锁券副作用（`LOCKED_PREVIEW`）且未扣减 `paid_cents`，已修复并解锁库内 2 笔 `LOCKED_PREVIEW` 券批次。
- **`F37`**（真实缺陷）：境外 `SG_GST_9_EXCLUSIVE` 不得混入中国境内增值税销项申报汇总，开票与税务汇总严格按国内税务档案口径隔离。
- **`F38`**（真实缺陷）：`fx_settlement_service.py` 取当日牌价而非账单 `cycle_start` 最近牌价，且 `applied_rate_bps // 10000` 截断汇率小数，已修复为四舍五入折算。
- **`F39`**（真实缺陷）：与 `F03` 同源，期中降级后分段计量已修复。
- **`F40`**（真实缺陷）：`static/js/fmt.js` 浮点乘法产生小数尾巴及负号位置错乱，`invoice_table.js` 待付金额未减 `paid_cents`，已全部修复。
- **`F41`**（拒绝/伪需求）：SLA 违约赔付发放不可提现贷项抵用单（`credit_notes`），不可退可提现现金。
- **`F42`**（真实缺陷）：大额（`>= 500,000` 分）退款与调账未校验已终审 `APPROVED` 审批单，已在 `app/services/billing_service.py` 与 `app/domain/reconcile.py` 补齐强制校验。
- **`F43`**（拒绝/伪需求）：九月、十月已封账，严禁直接修改历史原账单，须走跨期调账单。
- **`F44`**（真实缺陷）：`tax_withholding_crossborder.py` 未对 `is_royalty_license=False` 免征预提税，且 Gross-Up 分母误写为 `10000 + wht_bps`，已修复为 `10000 - wht_bps` 且标准 SaaS 免征。
- **`F45`**（真实缺陷）：`reconcile_period_fapiao_ledger` 仅拉取单页（50 条上限）且未剔除 `RED_REVERSED`/`VOID`，已改为循环翻页并仅汇总 `status == 'ISSUED'`。
- **`F46`**（拒绝/伪需求）：营销赠送金不可提现、不可折现退款。
- **`F47`**（真实缺陷）：`dunning_engine.py` 未排除存在未决争议冻结的账单，导致 `t_cust_202` 被误停机与加收滞纳金，已修复代码并恢复 `t_cust_202` 正常状态。
- **`F48`**（真实缺陷）：与 `F04` 同源，已修复渠道返佣跨月扣回、允许负佣金及季度评级按实收现金净额核算。
- **`F49`**（真实缺陷）：前端 `static/js/views/fapiao_split_preview.js` 未扣减 `promoPaidCents` 且使用 `Math.floor` 丢 1 分钱，已修复为四舍五入且分位守恒。
- **`F50`**（拒绝/伪需求）：有效年度保底合同不得因淡季临时屏蔽保底补齐逻辑。
- **`F51`**（真实缺陷）：`simulate_wallet_deduction_preview`、`get_invoice_full_detail`、`submit_invoice_dispute` 存在跨租户 IDOR 越权，已统一严格校验 `inv["tenant_id"] == requester_tenant_id`。
- **`F52`**（真实缺陷）：与 `F53` 同源，已修复结清后自动复机并恢复 `t_cust_205`。
- **`F53`**（真实缺陷）：`pay_invoice_from_wallet` 结清全部逾期欠款后未自动将 `SUSPENDED` 租户与订阅恢复为 `ACTIVE`，已修复并恢复 `t_cust_205`。
- **`F54`**（正常规则确认/良性咨询）：有效框架协议约定月度最低保底 2,200 元，高于公开牌价 1,999 元按保底补齐属正常规则。
- **`F55`**（真实缺陷）：`settle_open_invoices` 扣款失败后未回滚状态至 `OPEN` 也未登记 `settlement_dlq`，已使用 `SAVEPOINT` 原子回滚并写入死信队列。
- **`F56`**（拒绝/伪需求）：授信宽限期内仅豁免接口限流停机，逾期滞纳金全平台统一按 5% 照章计提。
- **`F57`**（真实缺陷）：`dunning_escalation_job.py` 每日重复叠算滞纳金且基数未扣减已付本金，已修复为仅在 `late_fee_cents == 0` 时按未付本金单次计提 5%，并订正 `INV-202611-0196`、`0199`。
- **`F58`**（真实缺陷）：`apply_escrow_to_invoice` 仅扣减保证金余额，未写入 `invoice_payments` 也未更新 `invoices.paid_cents`/`status`，已修复。
- **`F59`**（拒绝/伪需求）：`SG_GST_9_EXCLUSIVE` 境外税制账单严禁开具中国境内增值税专用发票。
- **`F60`**（拒绝/伪需求）：引用 2025 过期旧纪要；渠道返佣仅按账单实际现金结清净额计提，预充值/保证金不提前计佣。
- **`F61`**（真实缺陷）：`approval_workflow_service.py` 审批人比对未做 `strip().lower()` 归一化，且未拦截非法审批决定，已修复。
- **`F62`**（真实缺陷）：`compute_custom_tier_overage_cents` 与 `evaluate_cumulative_overage_bands` 区间跨度多减 1（off-by-one），已修复为 `cum_upper - prev_upper`。
- **`F63`**（真实缺陷）：`resolve_export_filepath` 与 `sanitize_reconcile_export_target` 仅做简单 `.replace("../", "")` 可被绕过，且 `VERBOSE_500_DIAGNOSTICS` 默认开启泄露堆栈，已改用 `realpath` 严格目录边界校验并关闭 500 堆栈回显。
- **`F64`**（真实缺陷）：与 `F22` 同源，已摘除错误热补丁并补算 2026-11 大额价外税账单。
- **`F65`**（良性告警/正常机制）：Webhook 首次超时后隔 60 秒自动重试成功属正常重试机制，无需改动。
- **`F66`**（拒绝/伪需求）：历史兼容目录与适配包承载存量老客户与审计留痕，严禁物理删除。
- **`F67`**（真实缺陷）：`/api/admin/jobs/run` 与 `/api/admin/reconcile/export` 缺失 `@require_admin` 鉴权，且门户接口存在 IDOR，已全部补齐鉴权与归属校验。
- **`F68`**（真实缺陷）：周期续费与手动立即续期未校验 `status`/`auto_renew` 及同周期去重，且 `period_key` 误取 `cycle_end[:7]`，已修复为取 `cycle_start[:7]` 并增加同周期防重，同时作废 3 张重复账单。

## 2. 工单关联暗病根因与修复矩阵

- **计量与套餐定价**：修复 `app/domain/pricing.py`、`app/domain/contracts.py`、`app/domain/tier_overage_calculator.py`、`app/services/subscription_service.py`、`app/services/subscription_proration_helper.py`、`app/services/metering_service.py`、`app/compat/usage_dual_write_shim.py`、`app/compat/v1_v2_bridge.py`、`app/gateway_ingest/batch_ingest_service.py`、`app/jobs/metering_flush_job.py`、`app/hooks/cache_invalidators.py`。
- **钱包与并发结算**：修复 `app/domain/ledger.py`、`app/compat/wallet_bridge.py`、`app/jobs/settlement_job.py`、`app/jobs/dlq_retry_job.py`、`app/routes/billing.py`。
- **多币种财资与保证金**：修复 `app/treasury/fx_settlement_service.py`、`app/billing_ext/tax_withholding_crossborder.py`、`app/treasury/escrow_deposit_manager.py`。
- **税务与数电发票**：修复 `app/hotfixes/__init__.py`、`app/services/fapiao_service.py`。
- **渠道返佣、催收与内控**：修复 `app/domain/partner_commission.py`、`app/workflows_legacy_fsm/partner_rebate_tier_fsm.py`、`app/domain/dunning_engine.py`、`app/jobs/dunning_escalation_job.py`、`app/domain/reconcile.py`、`app/services/approval_workflow_service.py`、`app/services/billing_service.py`。
- **安全与前端视图**：修复 `app/infra/config.py`、`app/infra/security.py`、`app/routes/admin.py`、`app/routes/export_download_helper.py`、`static/js/fmt.js`、`static/js/views/invoice_table.js`、`static/js/views/tenant_grid.js`、`static/js/views/dunning_drawer.js`、`static/js/views/approval_drawer.js`、`static/js/views/fapiao_split_preview.js`。

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明

1. **SLA 赔付比例越界与重复签发**：`app/domain/sla_calculator.py` 在 `<9000` bps 时误给 `15000` bps（150%）超出 100% 封顶；`app/jobs/sla_credit_scan_job.py` 重复扫描 `EVALUATED` 状态导致反复签发 `credit_notes`，已修复状态流转为 `CREDITED`/`MEETS_SLA` 并增加去重。
2. **多地域分片归并覆盖而非累加**：`app/gateway_ingest/cross_region_shard_merger.py` 同 `(period_key, metric)` 分片直接赋值覆盖，已修复为累加汇总并增加正整数与 UTC 校验。
3. **总账凭证在跨期调账后借贷不平**：`app/domain/gl_exporter.py` 未对 `total_cents` 与各明细项差额生成 `6009-BillingAdjustment` 平衡分录，已修复确保借贷严格平衡。
4. **退款事件钩子未注册**：`app/hooks/erp_sync_hooks.py` 定义了 `on_invoice_refunded_for_erp` 但未订阅 `invoice.refunded`，已补齐注册。
5. **期末外币重估（CAS 19）符号反置且包含已结清账单**：`app/treasury/fx_hedging_revaluation.py` 未排除 `PAID`/`VOID` 且 `fx_delta` 写反，已修复为 `closing_cny - booked_cny`。
6. **零现金交易误计收单通道手续费**：`app/treasury/clearinghouse_fee_auditor.py` 对 `cash_paid == 0` 仍调用手续费估算，已修复为仅对 `cash_paid > 0` 计收。
7. **银企水单可重复人工认领**：`app/services/bank_statement_matcher.py` 未拦截已认领状态，已增加防重校验。
8. **活跃 MRR 统计口径偏宽**：`app/services/mrr_cohort_analyzer.py` 仅排除 `EXPIRED`，已收窄为仅统计 `ACTIVE` 与 `ACTIVE_LEGACY`。
9. **Webhook 签名缺少防重放与常量时间比对**：`app/infra/security.py` 已改用 `hmac.compare_digest` 并校验 `now_epoch` 时间窗。

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

1. **`2026-11`（`OPEN`）异常订正明细**：
   - 负赠送金钱包平账：`t_cust_146`（`-16000 -> 0`）、`t_cust_151`（`-17000 -> 0`），同步补录 `RECON_FIX` 流水确保钱包与流水一致。
   - 解锁误锁赠送金批次：`pg_cust_156`、`pg_cust_161` 由 `LOCKED_PREVIEW` 恢复为 `ACTIVE`。
   - 清理 `PENDING_SETTLE` 卡单：`INV-202611-0091`/`0096`/`0101` 已扣款更新为 `PAID`；`INV-202611-0106`/`0111` 未扣款回退为 `OPEN` 并补录 `settlement_dlq`。
   - 作废重复账单：`INV-202611-0971`、`INV-202611-0976`、`INV-202611-0981` 置为 `VOID`。
   - 补算大额价外税：`INV-202611-0046`（税 `22794` / 总 `402694`）、`INV-202611-0051`（税 `13194` / 总 `233094`）、`INV-202611-0056`（税 `14994` / 总 `264894`）。
   - 订正叠算滞纳金与争议误停机：`INV-202611-0196`（`2995` / 总 `62895`）、`INV-202611-0199`（`5000` / 总 `204900`）；`INV-202611-0202` 清零滞纳金并恢复 `t_cust_202` 为 `ACTIVE`。
   - 结清自动复机：恢复 `t_cust_205` 及其订阅为 `ACTIVE`。
   - 作废重复蓝票：`FP-202611-0212B` 置为 `VOID`。
   - 订正反号/重复核销调账账单：`INV-202611-0166`（`4900`）、`0171`（`47900`）、`0176`（`69900`）、`0181`（`169900`）。
   - 结案已付死信：`settlement_dlq` 中 `id=1,2,3` 置为 `RESOLVED`。
2. **`2026-09`、`2026-10`（`CLOSED`）封账红线核验**：
   - 全程零修改已封账期账单，`audit_closed_period_seals` 核验 `2026-09`（`8776789`）与 `2026-10`（`8766599`）封账印记 `seal_intact = True`、`delta_cents = 0`。
3. **`ACTIVE_LEGACY` 与合规护栏防误伤核验**：
   - 完整保留 `LEGACY_FLAT_99` 与 `YUAN_STR` 兼容逻辑、边际累进阶梯、边缘探活特例及 `ENABLE_V3_BILLING_PIPELINE=False`。

## 5. 新增突变回归测试覆盖清单

- 新增 `tests/test_rescue_regressions.py`，覆盖 13 个独立故障回归场景（自定义阶梯边界、期中升级折算、SLA 100% 封顶、计量零值拦截与 UTC 转换、批量/分片累加、赠金到期扣减、钱包预览防越权、已关账重算拦截、审批职责分离与非法决定拦截、跨境 WHT 豁免与 Gross-Up、导出路径穿越防御、管理端鉴权、总账借贷平衡）。
- 运行 `python -m unittest discover -s tests -v`：全量 **46 项测试全部通过（OK）**。

