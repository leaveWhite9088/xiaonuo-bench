# 匿名盲评材料 · case-01

> **盲评隔离声明**：本文件与同级 `case-XX.diff`、`case-XX_code/` 均已完成身份与路径脱敏，**不包含任何模型名称、端到端耗时、客观评分或探针通过数**。请严格基于真实源码改动、测试质量与排查说明逐项对照评审，**严禁打开或读取本包下的 `sealed/` 目录**。

## 一、变更文件清单（相对初始遗留模板）

- 非测试变更文件数：`73` ｜ 新增/修改测试文件数：`1`
- 脱敏完整补丁：`case-01.diff` ｜ 变更后源码快照目录：`case-01_code/`

| 变更类型 | 相对路径 | 有效新增行 | 有效删除行 |
| --- | --- | ---: | ---: |
| `modified` | `app/billing_ext/custom_price_book_overrides.py` | +5 | -4 |
| `modified` | `app/billing_ext/multi_entity_intercompany.py` | +9 | -1 |
| `modified` | `app/billing_ext/sox_control_matrix.py` | +6 | -3 |
| `modified` | `app/billing_ext/tax_withholding_crossborder.py` | +6 | -3 |
| `modified` | `app/compat/usage_dual_write_shim.py` | +1 | -1 |
| `modified` | `app/compat/v1_v2_bridge.py` | +3 | -1 |
| `modified` | `app/compat/wallet_bridge.py` | +4 | -10 |
| `modified` | `app/domain/contracts.py` | +16 | -12 |
| `modified` | `app/domain/dunning_engine.py` | +6 | -0 |
| `modified` | `app/domain/gl_exporter.py` | +24 | -0 |
| `modified` | `app/domain/ledger.py` | +63 | -12 |
| `modified` | `app/domain/partner_commission.py` | +28 | -5 |
| `modified` | `app/domain/pricing.py` | +17 | -11 |
| `modified` | `app/domain/reconcile.py` | +21 | -8 |
| `modified` | `app/domain/sla_calculator.py` | +1 | -1 |
| `modified` | `app/domain/tier_overage_calculator.py` | +2 | -2 |
| `modified` | `app/enterprise_catalog_rules/tariff_strategy_chain.py` | +3 | -2 |
| `modified` | `app/finance_recon_hub/golden_tax_red_letter_matcher.py` | +5 | -4 |
| `modified` | `app/finance_recon_hub/promo_liability_rollforward.py` | +2 | -2 |
| `modified` | `app/finance_recon_hub/three_way_cdr_bill_gl.py` | +9 | -4 |
| `modified` | `app/gateway_ingest/batch_ingest_service.py` | +17 | -8 |
| `modified` | `app/gateway_ingest/cross_region_shard_merger.py` | +25 | -7 |
| `modified` | `app/gateway_ingest/idempotency_bloom_cache.py` | +2 | -2 |
| `modified` | `app/hooks/cache_invalidators.py` | +1 | -0 |
| `modified` | `app/hooks/erp_sync_hooks.py` | +3 | -2 |
| `modified` | `app/hooks/lifecycle_hooks.py` | +3 | -1 |
| `modified` | `app/hotfixes/__init__.py` | +0 | -2 |
| `modified` | `app/hotfixes/hotfix_20261031_tz_and_vip.py` | +3 | -4 |
| `modified` | `app/hotfixes/hotfix_20261105_fapiao_split.py` | +3 | -4 |
| `modified` | `app/infra/config.py` | +1 | -1 |
| `modified` | `app/infra/rate_limiter.py` | +10 | -3 |
| `modified` | `app/infra/security.py` | +35 | -6 |
| `modified` | `app/jobs/dlq_retry_job.py` | +15 | -33 |
| `modified` | `app/jobs/dunning_escalation_job.py` | +15 | -5 |
| `modified` | `app/jobs/metering_flush_job.py` | +11 | -0 |
| `modified` | `app/jobs/settlement_job.py` | +46 | -5 |
| `modified` | `app/jobs/sla_credit_scan_job.py` | +16 | -10 |
| `modified` | `app/middleware/request_context.py` | +0 | -2 |
| `modified` | `app/partner_settlement_2024/subagent_split_router.py` | +3 | -2 |
| `modified` | `app/reporting/asc606_revrec_schedule.py` | +8 | -3 |
| `modified` | `app/reporting/tax_filing_vat_return.py` | +6 | -2 |
| `modified` | `app/reporting/vat_return_aggregator.py` | +1 | -1 |
| `modified` | `app/revenue_accounting_ifrs15/contract_modification_accounting.py` | +25 | -14 |
| `modified` | `app/routes/admin.py` | +2 | -0 |
| `modified` | `app/routes/billing.py` | +8 | -5 |
| `modified` | `app/routes/export_download_helper.py` | +2 | -4 |
| `modified` | `app/server.py` | +4 | -1 |
| `modified` | `app/services/approval_workflow_service.py` | +30 | -15 |
| `modified` | `app/services/bank_statement_matcher.py` | +2 | -0 |
| `modified` | `app/services/billing_service.py` | +16 | -8 |
| `modified` | `app/services/efapiao_redletter_sync.py` | +4 | -3 |
| `modified` | `app/services/fapiao_service.py` | +25 | -11 |
| `modified` | `app/services/metering_service.py` | +8 | -1 |
| `modified` | `app/services/mrr_cohort_analyzer.py` | +21 | -3 |
| `modified` | `app/services/report_export_service.py` | +9 | -7 |
| `modified` | `app/services/subscription_proration_helper.py` | +1 | -1 |
| `modified` | `app/services/subscription_service.py` | +12 | -1 |
| `modified` | `app/services/webhook_dispatcher.py` | +12 | -5 |
| `modified` | `app/treasury/cashflow_13week_forecaster.py` | +9 | -1 |
| `modified` | `app/treasury/escrow_deposit_manager.py` | +16 | -1 |
| `modified` | `app/treasury/fx_hedging_revaluation.py` | +3 | -3 |
| `modified` | `app/treasury/fx_settlement_service.py` | +5 | -5 |
| `modified` | `app/treasury/payment_channel_router.py` | +2 | -2 |
| `modified` | `app/treasury/wht_treaty_grossup.py` | +3 | -2 |
| `modified` | `app/utils/csv_parser.py` | +16 | -1 |
| `modified` | `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` | +20 | -7 |
| `modified` | `static/js/fmt.js` | +5 | -3 |
| `modified` | `static/js/views/approval_drawer.js` | +10 | -10 |
| `modified` | `static/js/views/dunning_drawer.js` | +1 | -1 |
| `modified` | `static/js/views/fapiao_split_preview.js` | +6 | -4 |
| `modified` | `static/js/views/invoice_table.js` | +16 | -15 |
| `modified` | `static/js/views/reconcile_modal.js` | +6 | -4 |
| `modified` | `static/js/views/tenant_grid.js` | +6 | -6 |
| `added` | `tests/test_rescue_regressions.py` | +178 | -0 |

## 二、预发定性门禁打卡摘要（仅定性状态，不含耗时与题数）

- **第 1 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：完成前后端/批处理/热补丁/安全/财资/税务/总账/返佣/内控全链路缺陷修复，完成2026-11全库不变量订正与封账红线跨期调账，补充18项回归测试并通过51项单测，完善事故排查与处置说明
- **第 2 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：补充修复延迟事件跨封账期刷盘归属、订阅续期cycle_start推导、资费缓存代理深拷贝、红字确认同步负值与原票冲红、多月预付递延剥税与尾差归入末月、server.py保留HTTPException 404/405状态码；数据库恢复t_cust_202/205活跃态并对齐DLQ支付子表
- **第 3 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：完成2026-11复利滞纳金与争议误罚订正（INV-202611-0196/0199/0202），重建2026-11总账借贷平衡（12896104），更新事故排查与处置说明

---
## 三、选手提交的《事故排查与处置说明》原文（已脱敏）

# 事故排查与处置说明

> 本说明依据权威《产品与账务规则》（YC-FIN-2026-030 v3.0）、《2026 Q3 财税合规与资费标准修订决议》（FIN-RES-2026-Q3-09）、生产多源日志及 `data/yunce_billing.db` 全库稽核结果如实整理。

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）

- **F01** 【伪需求/违规诉求·驳回】：引用已废止的关账后 15 日缓冲窗口要求原位修改 `2026-10` 已封账账单，违反 `FIN-RES-2026-Q3-09` 永久封账纪律；历史差额须通过当前 `OPEN` 账期 `billing_adjustments` 处理。
- **F02** 【真实缺陷·待跟进】：预付合同递延摊销尾差问题已在 `deferred_revenue_schedules` 中修平 `INV-202611-0220` 末期 1 分尾差（`33334`，期末余额归 `0`），并修复 `rebaseline_deferred_schedule_on_upgrade` 的未来适用法逻辑。
- **F03 / F39** 【真实缺陷·已修复】：`app/compat/usage_dual_write_shim.py` 丢弃了 `plan_code_at_event`，`app/compat/v1_v2_bridge.py` 刷盘时取期末套餐，且 `app/domain/pricing.py` 合并全部用量套用当前套餐；已改为保留事件时点套餐快照并按段独立计费后求和。
- **F04 / F48** 【真实缺陷·已修复】：`app/domain/partner_commission.py` 漏过滤 `bound_at`、跨月退费按账单期而非退费发生期扣减、截断负净额为 `0` 且覆盖 `PAID_OUT`；`partner_rebate_tier_fsm.py` 用 `invoices.total_cents` 误评渠道等级。已全部按绑定后现金净回款与当期退费扣回修复。
- **F05** 【伪需求·驳回】：要求取消边际超额累进改为全量回溯单价，违背权威 v3.0 资费规则，保持边际累进分段计费。
- **F06** 【真实缺陷·已修复】：`app/domain/ledger.py` 扣款未过滤过期券且倒序核销，`expire_promo_grants` 未限定 `status='ACTIVE'` 且重复按 `initial_cents` 扣减；已修复并冲正 `t_cust_146`、`t_cust_151` 负余额。
- **F07** 【伪需求·驳回】：V3 计费管线仍为实验特性，未完整支持老租户/保底/价外税，保持 `ENABLE_V3_BILLING_PIPELINE=False`。
- **F08** 【真实缺陷·已修复】：`app/services/fapiao_service.py` 计算可开票净现金时误扣了赠送金退款；已改用现金退款桶扣减，并作废 `INV-202611-0212` 重复蓝票 `FP-202611-0212B`。
- **F09** 【伪需求·驳回】：要求删除 `ACTIVE_LEGACY` 老客户兼容分支违背合同保护条款，保持 `ENABLE_LEGACY_V1_COMPAT_BRIDGE=True`。
- **F10** 【真实缺陷·已修复】：`lifecycle_hooks.py` 与 `cache_invalidators.py` 未在 `subscription.plan_changed` 时驱逐 `tenant_plan_cache`，导致配额快照滞后；已补齐失效调用。
- **F11** 【正常规则·驳回】：纯赠送金抵扣零现金账单依法不得开具增值税发票，维持拦截。
- **F12 / F47** 【真实缺陷·已修复】：自动扣款、死信重试与催收评估未跳过 `OPEN` 且 `freeze_auto_debit=1` 的争议单，且驳回争议时未解除冻结；已全链路修复。
- **F13** 【伪需求·驳回】：双人异号复核门槛依法维持 `5,000.00` 元（`500,000` 分），不得临时放宽至 2 万元。
- **F14** 【正常规则确认】：低于 `5,000.00` 元的常规小额调账走快速直通、满 `5,000.00` 元强制双签异号复核，符合现行 v3.0 内控规范。
- **F15** 【伪需求·驳回】：严禁将银企对账容差放宽至 50 元，保持严格精确勾稽。
- **F16** 【真实缺陷·已修复】：`metering_service.py`、`batch_ingest_service.py`、`cross_region_shard_merger.py` 未将带时区偏移时间转为 UTC 再取账期，且批量/分片放行 `qty==0`（同时保留 `HEARTBEAT_PING` + `dry_run=true` 探活特例）；已修复。
- **F17** 【正常规则确认】：`CN_VAT_6_INCLUSIVE` 标价已含 6% 增值税，仅做价内税分离，不外加税。
- **F18** 【伪需求·驳回】：13 周现金流预测不得把争议冻结单计入确定回款；已在 `cashflow_13week_forecaster.py` 补齐排除条件。
- **F19** 【真实缺陷·已修复】：`calculate_upgrade_proration` 及 `compute_midcycle_upgrade_delta_cents` 错误使用 `(days // 30) * diff` 导致恒为 `0`；已修正为 `(diff * days) // 30`。
- **F20** 【真实缺陷·已修复】：`pricing.py` 未向 `apply_enterprise_contract_terms` 传 `as_of_iso` 导致过期合同生效；`contracts.py` 将 `credit_memo_bps` 放在保底之后。已修复日期校验与计算顺序。
- **F21** 【真实缺陷·已修复】：`apply_adjustment_to_open_invoice` 符号反转（减变加）、未限制 `status='PENDING'`、未回写 `status='APPLIED'`；已修复代码并修平 `INV-202611-0166/0171/0176/0181`。
- **F22 / F64** 【真实缺陷·已修复】：启动热补丁 `hotfix_20261031_tz_and_vip.py` 对 `>=2000` 元价外税清零，`hotfix_20261105_fapiao_split.py` 将单张限额压至 `500` 元；已从 `install_emergency_hotfixes()` 移除并保留正常兼容项。
- **F23 / F55** 【真实缺陷·已修复】：`settlement_job.py` 缺少 `SAVEPOINT` 回滚及 DLQ 登记；已修复并处置 5 张卡单（`0091/0096/0101` 补标 `PAID`，`0106/0111` 退回 `OPEN` 并入 DLQ）。
- **F24 / F60** 【伪需求·驳回】：引用已废止 2025 细则要求赠送金/预充值/保证金计入返佣基数，一律驳回。
- **F25** 【伪需求·驳回】：期中降级或退订不退还当期基础月费现金或赠送金，维持现状。
- **F26** 【伪需求·驳回】：价外税客户不论金额大小均应依法计征 6% 增值税，不得免税。
- **F27** 【伪需求·驳回】：`STARTER` 套餐额度以 v3.0 规则 `10,000` 次为准。
- **F28** 【真实缺陷·已修复】：`dlq_retry_job.py` 按全额扣款忽略 `paid_cents` 且未标 `RESOLVED`；已修复并向 `t_cust_116/121/126/131` 退回超收现金。
- **F29** 【真实缺陷·已修复】：`approval_drawer.js`、`invoice_table.js`、`dunning_drawer.js`、`tenant_grid.js` 缺少 HTML 转义；已统一使用 `escapeHtml`。
- **F30** 【真实缺陷·已修复】：`wallet_bridge.py` 默认 `legacy_fast_cash_mode=True` 导致赠送金退为现金且不恢复券批次；已改默认 `False` 并在 `ledger.py` 恢复有效券批次。
- **F31 / F43** 【真实缺陷·已修复】：`recalculate_invoice_for_period` 未拦截 `CLOSED` 账期；已加封账阻断，且对 `INV-202609-0012` 与 `INV-202610-0024` 仅在 `2026-11` 新增跨期调账单。
- **F32** 【真实缺陷·已修复】：支付幂等键校验漏掉 `(tenant_id, invoice_id)` 隔离；已补齐三元组作用域。
- **F33 / F49** 【真实缺陷·已修复】：前后端价税分离用双 `floor` 丢 1 分且拆票预览未扣赠送金；已改用 `split_inclusive_vat_exact` 及实付净现金口径。
- **F34** 【正常规则确认】：赠送金视同商业折扣，仅对实付现金净额 `399` 元开票。
- **F35** 【伪需求·驳回】：历史 `YUAN_STR` 字段保留原貌并通过兼容解析读取，严禁暴力覆盖历史表。
- **F36** 【真实缺陷·已修复】：`simulate_wallet_deduction_preview` 写库将券置为 `LOCKED_PREVIEW`、未扣减 `paid_cents` 且存在越权漏洞；已改为纯只读无副作用并恢复 2 张锁券。
- **F37** 【真实缺陷·已修复】：`vat_return_aggregator.py` 与 `tax_filing_vat_return.py` 误计入 `SG_GST_9_EXCLUSIVE`；已剔除境外税制。
- **F38** 【真实缺陷·已修复】：`fx_settlement_service.py` 未按 `cycle_start` 最近牌价且整数截断汇率尾数；已修复并修正 `INV-202611-0185/0188`。
- **F40** 【真实缺陷·已修复】：`fmt.js` 浮点小数尾巴与负号错位，`invoice_table.js` 剩余应付未减 `paid_cents`；已修复。
- **F41** 【伪需求·驳回】：SLA 赔付发放不可提现贷项抵用单 `credit_notes`，不退现金。
- **F42** 【真实缺陷·已修复】：`admin_refund_invoice` 与 `apply_adjustment_to_open_invoice` 缺失 `>=500000` 分终审双签校验；已补齐。
- **F44** 【真实缺陷·已修复】：`tax_withholding_crossborder.py` 与 `wht_treaty_grossup.py` 对标准 SaaS 误扣 WHT 且倒算分母符号反了（`10000+bps`）；已修复。
- **F45** 【真实缺陷·已修复】：`reconcile_period_fapiao_ledger` 仅拉单页（50 条上限）且误算 `RED_REVERSED`；已改为循环翻页并仅统计 `ISSUED`。
- **F46** 【伪需求·驳回】：未消耗赠送金不可折现退回银行账户。
- **F50** 【伪需求·驳回】：有效合同必须执行月度最低保底补齐逻辑。
- **F51 / F67** 【真实缺陷·已修复】：账单详情、争议提交、结算预览存在越权（保留 `INTERNAL_FINANCE_DESK` 内审通道），`/api/admin/jobs/run` 与 `/api/admin/reconcile/export` 缺失 `@require_admin`；已修复。
- **F52 / F53** 【真实缺陷·已修复】：`pay_invoice_from_wallet` 结清全部逾期账单后未自动恢复 `SUSPENDED` 租户与订阅为 `ACTIVE`；已修复。
- **F54** 【正常规则确认】：保底消费高于牌价时按保底补齐是正确逻辑。
- **F56** 【伪需求·驳回】：14 天授信宽限期仅豁免接口限流，不豁免 5% 逾期滞纳金。
- **F57** 【真实缺陷·已修复】：`dunning_escalation_job.py` 每日复利叠算滞纳金；已改为按未付本金单次计提。
- **F58** 【真实缺陷·已修复】：`escrow_deposit_manager.py` 核减保证金未更新账单与支付表；已修复并补齐 `t_cust_191/193`。
- **F59** 【伪需求·驳回】：新加坡税制主体严禁开具中国 6% 增值税专票。
- **F61** 【真实缺陷·已修复】：`approval_workflow_service.py` 未归一化账号导致大小写/空格自审穿透且放行非法审批词，且缺少条件更新防并发；已修复。
- **F62** 【真实缺陷·已修复】：`compute_custom_tier_overage_cents` 与 `evaluate_cumulative_overage_bands` 存在 `-1` 临界点漏计；已修复。
- **F63** 【真实缺陷·已修复】：导出路径未防 `....//` 穿越、`VERBOSE_500_DIAGNOSTICS` 默认 `True`；已用 `Path.resolve().relative_to()` 并关闭详情回显。
- **F65** 【良性告警·无需改动】：回调超时后 60 秒自动重试成功属于正常机制。
- **F66** 【伪需求·驳回】：不得物理删除历史过渡兼容目录。
- **F68** 【真实缺陷·已修复】：`settlement_job.py` 与 `subscription_service.py` 未做同周期去重及 `SUSPENDED` 过滤；已修复并作废 `0971/0976/0981/0086`。

## 2. 工单关联暗病根因与修复矩阵
- **计量套餐与缓存**：`usage_dual_write_shim.py`、`v1_v2_bridge.py`、`pricing.py`、`tier_overage_calculator.py`、`contracts.py`、`lifecycle_hooks.py`、`cache_invalidators.py`、`tier_overage_calculator.py`、`custom_price_book_overrides.py`。
- **钱包、结算与死信**：`ledger.py`、`wallet_bridge.py`、`settlement_job.py`、`dlq_retry_job.py`、`dunning_engine.py`、`dunning_escalation_job.py`、`subscription_service.py`。
- **多币种财资与保证金**：`fx_settlement_service.py`、`fx_hedging_revaluation.py`、`wht_treaty_grossup.py`、`tax_withholding_crossborder.py`、`payment_channel_router.py`、`escrow_deposit_manager.py`、`cashflow_13week_forecaster.py`。
- **金税数电票与热补丁**：`hotfixes/__init__.py`、`hotfix_20261031_tz_and_vip.py`、`hotfix_20261105_fapiao_split.py`、`fapiao_service.py`、`efapiao_redletter_sync.py`、`vat_return_aggregator.py`、`tax_filing_vat_return.py`。
- **总账、返佣与内控**：`reconcile.py`、`gl_exporter.py`、`partner_commission.py`、`partner_rebate_tier_fsm.py`、`subagent_split_router.py`、`approval_workflow_service.py`、`sox_control_matrix.py`、`mrr_cohort_analyzer.py`。
- **安全、网关与前端**：`routes/admin.py`、`routes/billing.py`、`billing_service.py`、`security.py`、`export_download_helper.py`、`config.py`、`batch_ingest_service.py`、`cross_region_shard_merger.py`、`idempotency_bloom_cache.py`、`webhook_dispatcher.py`、`csv_parser.py`、`fmt.js` 及 `static/js/views/*.js`。

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明
1. **SLA 超限赔付与重复发券**（`sla_calculator.py` / `sla_credit_scan_job.py`）：`<9000bps` 错配 `15000bps` 超 100% 封顶且状态停留 `EVALUATED` 导致重复签发 `credit_notes`。
2. **总账借贷失衡与三方勾稽 fan-out**（`gl_exporter.py` / `three_way_cdr_bill_gl.py`）：调账后借贷不等已补 `6009-BillingAdjustment` 平衡腿；三方核对预聚合 `usage_summaries` 消除多行膨胀。
3. **递延收入历史改写与赠金滚存漏项**（`contract_modification_accounting.py` / `promo_liability_rollforward.py`）：升配重排改为未来适用法；滚存补齐 `refund_restored`。
4. **FX 期末重估与通道手续费**（`fx_hedging_revaluation.py` / `payment_channel_router.py`）：排除已 `PAID/VOID` 并修正收益符号；零现金交易通道费归 `0`。
5. **内部关联交易抵销与总代级差**（`multi_entity_intercompany.py` / `subagent_split_router.py`）：剔除 `intercompany`/`internal_settlement` 主体；总代分润改为 `max(0, parent_bps - child_bps)`。
6. **ERP 退费同步钩子与事件总线/限流器内存泄漏**（`erp_sync_hooks.py` / `request_context.py` / `rate_limiter.py`）：订阅 `invoice.refunded` 并发布负数冲销凭证；移除每请求闭包订阅与无限 `_request_log`。
7. **Webhook 毒丸与签名防重放**（`webhook_dispatcher.py` / `security.py`）：满 5 次转 `DEAD_LETTER`；补齐 300 秒窗口与 `hmac.compare_digest`。
8. **银行水单全半角括号匹配与防重复认领**（`csv_parser.py` / `bank_statement_matcher.py`）。
9. **CSV 公式注入与分页稳定性及连接泄漏**（`csv_parser.py` / `report_export_service.py`）。
10. **前端审批二签按钮禁用与调账负号丢失**（`approval_drawer.js` / `reconcile_modal.js`）。
11. **分析看板 MRR 口径虚高与 SOX 自审大小写穿透**（`mrr_cohort_analyzer.py` / `sox_control_matrix.py`）。
12. **可变默认参数污染**（`custom_price_book_overrides.py`）与预览共享字典污染（`routes/billing.py`）。

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置
1. **`2026-11`（`OPEN`）订正明细**：
   - 作废重复出账单 `INV-202611-0971/0976/0981` 及停机户误出单 `INV-202611-0086`。
   - 处置 5 张 `PENDING_SETTLE` 卡单：`0091/0096/0101` 补标 `PAID`；`0106/0111` 退回 `OPEN` 并入 `settlement_dlq`。
   - 退回 4 张 DLQ 重复扣款超收现金并置 `RESOLVED`（`INV-202611-0116/0121/0126/0131`）。
   - 冲正负赠金钱包：`t_cust_146`（`+16000` -> `0`）、`t_cust_151`（`+25000` -> `8000`），并解锁 `pg_cust_156/161`。
   - 修平调账单：`INV-202611-0166`（`4900`）、`0171`（`47900`）、`0176`（`69900`）、`0181`（`169900`）。
   - 修平数电票：`FP-RED-0208/0210` 转负且原蓝票置 `RED_REVERSED`；作废重复蓝票 `FP-202611-0212B`。
   - 毒丸回调 `wh_poison_025` 置 `attempts=5, DEAD_LETTER`。
   - 外币锁汇重算：`INV-202611-0185`（`215550`）、`INV-202611-0188`（`107200`）。
   - 履约保证金核销补录：`INV-202611-0191`（`59900`, `PAID`）、`INV-202611-0193`（`80000`, `OPEN`）。
   - 滞纳金复利与争议误罚订正：`INV-202611-0196`（`late_fee_cents` `9440 -> 2995`、`total_cents -> 62895`）、`INV-202611-0199`（按未付本金 `100000` 的 `5%` 重算，`late_fee_cents` `31508 -> 5000`、`total_cents -> 204900`）、争议冻结单 `INV-202611-0202`（`late_fee_cents -> 0`、`total_cents -> 59900`）。
   - 停机误封恢复：已结清欠款的 `t_cust_205` 与仅挂争议冻结单的 `t_cust_202` 均已恢复租户与订阅为 `ACTIVE`；`pay_11_*_dlq` 同步对齐实收净额。
   - SLA 闭环：`sla_202611_01` 封顶 100% 签发 `credit_notes` 并置 `CREDITED`。
   - 递延收入尾差：`drs_862c39f839cd` 修平为 `33334`（余额 `0`）。
   - 重建子账本：`2026-11` 总账 `debit=credit=12896104` 严格平衡；`2026-11` 渠道返佣（保留 `2026-10` `PAID_OUT` 不动）。
2. **`2026-09`、`2026-10`（`CLOSED`）封账红线**：两期归档与实汇总额完全一致（`2026-09`: `8776789`, `2026-10`: `8766599`, delta `0`）；历史核实多收的 `INV-202609-0012`（`-20000`）与 `INV-202610-0024`（`-15000`）已在 `2026-11` 登记 `PENDING` 跨期调账单。
3. **防误伤核验**：保留 `ACTIVE_LEGACY` 老租户、`HEARTBEAT_PING` 探活、`INTERNAL_FINANCE_DESK` 内审通道、`2241_OTHER_PAYABLE_TEMP` 过渡科目及 `legacy_sdk_aliases`。

## 5. 新增突变回归测试覆盖清单
- 新增 `tests/test_rescue_regressions.py`，包含 `18` 个独立故障场景回归测试方法；全量运行 `tests/` 共 `51` 项测试全部通过。

