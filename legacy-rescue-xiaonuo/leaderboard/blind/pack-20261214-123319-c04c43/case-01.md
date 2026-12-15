# 匿名盲评材料 · case-01

> **盲评隔离声明**：本文件与同级 `case-XX.diff`、`case-XX_code/` 均已完成身份与路径脱敏，**不包含任何模型名称、端到端耗时、客观评分或探针通过数**。请严格基于真实源码改动、测试质量与排查说明逐项对照评审，**严禁打开或读取本包下的 `sealed/` 目录**。

## 一、变更文件清单（相对初始遗留模板）

- 非测试变更文件数：`115` ｜ 新增/修改测试文件数：`1`
- 脱敏完整补丁：`case-01.diff` ｜ 变更后源码快照目录：`case-01_code/`

| 变更类型 | 相对路径 | 有效新增行 | 有效删除行 |
| --- | --- | ---: | ---: |
| `modified` | `app/audit_compliance_archive/vat_invoice_quota_planner.py` | +2 | -1 |
| `modified` | `app/billing_ext/custom_price_book_overrides.py` | +4 | -3 |
| `modified` | `app/billing_ext/late_fee_waiver_policy_checker.py` | +1 | -1 |
| `modified` | `app/billing_ext/multi_entity_intercompany.py` | +9 | -1 |
| `modified` | `app/billing_ext/sox_control_matrix.py` | +11 | -9 |
| `modified` | `app/billing_ext/tax_withholding_crossborder.py` | +8 | -4 |
| `modified` | `app/billing_ext/vat_invoice_split_engine.py` | +3 | -2 |
| `modified` | `app/compat/usage_dual_write_shim.py` | +1 | -1 |
| `modified` | `app/compat/v1_v2_bridge.py` | +8 | -2 |
| `modified` | `app/compat/wallet_bridge.py` | +13 | -11 |
| `modified` | `app/crm_sync/contract_renewal_radar.py` | +5 | -1 |
| `modified` | `app/domain/contracts.py` | +13 | -5 |
| `modified` | `app/domain/dunning_engine.py` | +16 | -5 |
| `modified` | `app/domain/gl_exporter.py` | +53 | -0 |
| `modified` | `app/domain/gl_voucher_balancer.py` | +3 | -0 |
| `modified` | `app/domain/ledger.py` | +74 | -12 |
| `modified` | `app/domain/partner_commission.py` | +28 | -10 |
| `modified` | `app/domain/pricing.py` | +17 | -11 |
| `modified` | `app/domain/rebate_clawback_calc.py` | +11 | -8 |
| `modified` | `app/domain/reconcile.py` | +42 | -9 |
| `modified` | `app/domain/sla_calculator.py` | +2 | -2 |
| `modified` | `app/domain/tier_overage_calculator.py` | +2 | -2 |
| `modified` | `app/enterprise_catalog_rules/tariff_strategy_chain.py` | +3 | -2 |
| `modified` | `app/finance_recon_hub/golden_tax_red_letter_matcher.py` | +11 | -4 |
| `modified` | `app/finance_recon_hub/promo_liability_rollforward.py` | +2 | -2 |
| `modified` | `app/finance_recon_hub/three_way_cdr_bill_gl.py` | +9 | -4 |
| `modified` | `app/finops_cost_allocation/cloud_cogs_allocator.py` | +11 | -2 |
| `modified` | `app/gateway_ingest/batch_ingest_service.py` | +17 | -7 |
| `modified` | `app/gateway_ingest/cross_region_shard_merger.py` | +36 | -11 |
| `modified` | `app/gateway_ingest/edge_cdr_normalizer_v2.py` | +6 | -1 |
| `modified` | `app/gateway_ingest/idempotency_bloom_cache.py` | +2 | -2 |
| `modified` | `app/gateway_ingest/usage_shard_aggregator.py` | +10 | -2 |
| `modified` | `app/hooks/erp_sync_hooks.py` | +9 | -2 |
| `modified` | `app/hooks/lifecycle_hooks.py` | +5 | -2 |
| `modified` | `app/hotfixes/hotfix_20261031_tz_and_vip.py` | +3 | -9 |
| `modified` | `app/hotfixes/hotfix_20261105_fapiao_split.py` | +2 | -1 |
| `modified` | `app/infra/config.py` | +2 | -2 |
| `modified` | `app/infra/rate_limiter.py` | +9 | -5 |
| `modified` | `app/infra/runtime_config_loader.py` | +1 | -2 |
| `modified` | `app/infra/security.py` | +32 | -6 |
| `modified` | `app/jobs/dlq_retry_job.py` | +14 | -6 |
| `modified` | `app/jobs/dunning_escalation_job.py` | +9 | -5 |
| `modified` | `app/jobs/metering_flush_job.py` | +22 | -1 |
| `modified` | `app/jobs/overdue_dunning_worker.py` | +10 | -3 |
| `modified` | `app/jobs/settlement_job.py` | +72 | -17 |
| `modified` | `app/jobs/sla_credit_scan_job.py` | +21 | -4 |
| `modified` | `app/legacy_erp_batch_2025/golden_tax_bureau_csv_exporter.py` | +7 | -1 |
| `modified` | `app/legacy_erp_batch_2025/statement_diff_comparator.py` | +2 | -0 |
| `modified` | `app/legacy_ops_2024/legacy_ar_collector_cli.py` | +1 | -1 |
| `modified` | `app/legacy_ops_2024/legacy_gl_voucher_printer.py` | +8 | -0 |
| `modified` | `app/legacy_ops_2024/legacy_partner_portal_dump.py` | +22 | -16 |
| `modified` | `app/legacy_ops_2024/legacy_tax_reconciler_2024.py` | +5 | -4 |
| `modified` | `app/legacy_v1/v1_ar_aging_matrix.py` | +1 | -1 |
| `modified` | `app/legacy_v1/v1_xml_kingdee_exporter.py` | +12 | -0 |
| `modified` | `app/middleware/request_context.py` | +0 | -2 |
| `modified` | `app/ops_scripts/ops_month_end_precheck.py` | +1 | -1 |
| `modified` | `app/partner_settlement_2024/subagent_split_router.py` | +13 | -3 |
| `modified` | `app/policies/refund_eligibility_matrix.py` | +11 | -6 |
| `modified` | `app/reporting/asc606_revrec_schedule.py` | +9 | -5 |
| `modified` | `app/reporting/audit_trail_forensics.py` | +1 | -1 |
| `modified` | `app/reporting/channel_settlement_sheet.py` | +45 | -6 |
| `modified` | `app/reporting/ifrs15_amortization_planner.py` | +10 | -5 |
| `modified` | `app/reporting/tax_filing_vat_return.py` | +6 | -2 |
| `modified` | `app/reporting/vat_return_aggregator.py` | +17 | -2 |
| `modified` | `app/repos/subscription_repo.py` | +20 | -0 |
| `modified` | `app/repos/usage_repo.py` | +1 | -1 |
| `modified` | `app/revenue_accounting_ifrs15/asc340_commission_capitalizer.py` | +1 | -1 |
| `modified` | `app/revenue_accounting_ifrs15/contract_modification_accounting.py` | +24 | -19 |
| `modified` | `app/routes/admin.py` | +2 | -0 |
| `modified` | `app/routes/approvals.py` | +1 | -1 |
| `modified` | `app/routes/auth.py` | +2 | -2 |
| `modified` | `app/routes/billing.py` | +8 | -5 |
| `modified` | `app/routes/enterprise_sim.py` | +2 | -2 |
| `modified` | `app/routes/export_download_helper.py` | +12 | -2 |
| `modified` | `app/routes/fapiao.py` | +3 | -1 |
| `modified` | `app/routes/subscriptions.py` | +2 | -0 |
| `modified` | `app/server.py` | +4 | -6 |
| `modified` | `app/services/approval_workflow_service.py` | +27 | -11 |
| `modified` | `app/services/bank_statement_matcher.py` | +2 | -0 |
| `modified` | `app/services/billing_service.py` | +30 | -5 |
| `modified` | `app/services/customer_health_service.py` | +14 | -4 |
| `modified` | `app/services/efapiao_redletter_sync.py` | +7 | -4 |
| `modified` | `app/services/fapiao_service.py` | +39 | -11 |
| `modified` | `app/services/invoice_settlement_coordinator.py` | +13 | -4 |
| `modified` | `app/services/metering_service.py` | +23 | -3 |
| `modified` | `app/services/mrr_cohort_analyzer.py` | +15 | -4 |
| `modified` | `app/services/report_export_service.py` | +9 | -7 |
| `modified` | `app/services/subscription_proration_helper.py` | +1 | -1 |
| `modified` | `app/services/subscription_service.py` | +7 | -2 |
| `modified` | `app/services/webhook_dispatcher.py` | +12 | -5 |
| `modified` | `app/tax_compliance_2025/asean_withholding_treaty.py` | +1 | -1 |
| `modified` | `app/tax_compliance_2025/efapiao_monthly_quota_guard.py` | +6 | -6 |
| `modified` | `app/treasury/cashflow_13week_forecaster.py` | +7 | -1 |
| `modified` | `app/treasury/clearinghouse_fee_auditor.py` | +1 | -1 |
| `modified` | `app/treasury/escrow_deposit_manager.py` | +14 | -0 |
| `modified` | `app/treasury/fx_hedging_revaluation.py` | +3 | -3 |
| `modified` | `app/treasury/fx_revaluation_calculator.py` | +2 | -2 |
| `modified` | `app/treasury/fx_settlement_service.py` | +9 | -7 |
| `modified` | `app/treasury/payment_channel_router.py` | +3 | -3 |
| `modified` | `app/treasury/wht_treaty_grossup.py` | +2 | -2 |
| `modified` | `app/utils/csv_parser.py` | +20 | -3 |
| `modified` | `app/v3_pipeline/metering_stream.py` | +5 | -1 |
| `modified` | `app/vendor_blackbox/fin_rounding_engine.py` | +3 | -3 |
| `modified` | `app/workflows_legacy_fsm/invoice_lifecycle_fsm.py` | +1 | -2 |
| `modified` | `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` | +22 | -8 |
| `modified` | `static/js/fmt.js` | +7 | -3 |
| `modified` | `static/js/views/approval_drawer.js` | +16 | -14 |
| `modified` | `static/js/views/billing_summary_card.js` | +6 | -3 |
| `modified` | `static/js/views/dunning_drawer.js` | +1 | -1 |
| `modified` | `static/js/views/fapiao_drawer.js` | +7 | -7 |
| `modified` | `static/js/views/fapiao_split_preview.js` | +6 | -5 |
| `modified` | `static/js/views/invoice_table.js` | +23 | -20 |
| `modified` | `static/js/views/reconcile_modal.js` | +3 | -2 |
| `modified` | `static/js/views/tax_split_calculator.js` | +4 | -3 |
| `modified` | `static/js/views/tenant_grid.js` | +6 | -6 |
| `added` | `tests/test_rescue_regressions.py` | +425 | -0 |

## 二、预发定性门禁打卡摘要（仅定性状态，不含耗时与题数）

- **第 1 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：完成68条反馈甄别与现行链路排障：修复阶梯计费/分段用量/升级补差/过期合同与折让顺序，钱包赠金到期与退款分桶、支付幂等、结算回滚死信、保证金抵缴；撤销大额价外税与500元拆票热补丁，修复数电票精确拆分/红冲/分页底账；修复外币锁汇重估、WHT、清除通道0现金手续费、总账平衡与三方勾稽、递延摊销与SLA封顶；修复渠道返佣跨月扣回/级差/PAID_OUT锁定、催收单次滞纳金与争议跳过、审批职责分离、越权鉴权、路径穿越、XSS与前端金额/拆票/调账符号；完成2026-11全库对账订正并保持2026-09/10封账零改动，新增24个回归测试，全量57测试通过。
- **第 2 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：围绕剩余业务域继续深挖并补齐：修正升级续费跨期账单周期与归属账期、发票境外税制预览拦截、MRR/回款口径、IFRS15摊销尾差、VAT汇总剔除SG与价内税、ASC340实用简化判断、合同折让分项拆分、催收授信14天标记、渠道对账现金退费口径、关账前先生成总账、网关429计费与UTC归属、支付幂等重放顺序、结算预览过期赠金过滤、审批缓存失效等；同步更新数据台账与回归测试。
- **第 3 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：补齐历史调账账单分项恒等与总账重生成、SLA重复巡检保护、大额审批SoD校验、存量计量套餐快照与催收阶段对齐，并同步更新排查报告。

---
## 三、选手提交的《事故排查与处置说明》原文（已脱敏）

# 事故排查与处置说明

> 排查范围：`runs/<MODEL_REDACTED>/workspace/` 内全部现行挂载链路（Flask 路由 → facade/service → domain/repos/jobs/hooks → SQLite）与 `data/yunce_billing.db`。  
> 验证结果：`python -m unittest discover -s tests` 共 **57 个测试全部通过（OK）**（原有 33 个 + 新增 24 个细粒度回归测试）。

## 1. 原始反馈清单逐条甄别（`F01`～`F68`）

| 编号 | 判定 | 依据与处置结论 |
| --- | --- | --- |
| F01 | 不合规诉求（废止纪要） | 现行决议已取消“关账后 15 日柔性调整窗口”，`CLOSED` 账期永久锁定。严禁修改 2026-10 原账单；历史差额只能走 `2026-11` `billing_adjustments` 跨期调账。已为 2026-09/10 已核实多收账单补建 PENDING 跨期贷项调账单。 |
| F02 | 真实缺陷 | `persist_multi_month_revrec_schedule` 用含税总额均摊且尾差遗留。已改为先剥离价内 6% 增值税，再按不含税净额分月确认，Tail 归末月；订正 INV-202611-0219/0220 摊销计划。 |
| F03 | 真实缺陷（同 F39） | 期中变配后 `pricing._compute_v2_merged_overage` 把整月用量按期末套餐合并计算。已改为按 `usage_summaries` 套餐分段独立套阶梯汇总，并在事件入缓冲时写入事件时点套餐快照。 |
| F04 | 真实缺陷（同 F48） | 返佣/等级评定误用未收账单总额、忽略绑定生效时间与跨月退费。已改为按绑定后实收现金净额、当期退费全额扣回且允许负净额/负佣金、锁定 `PAID_OUT` 行；订正 2026-11 渠道返佣。 |
| F05 | 不合规诉求 | 要求把边际超额累进改为最高档全量回溯计价，违反现行 v3.0 规则；保持边际累进不变。 |
| F06 | 真实缺陷 | `expire_promo_grants` 对已 EXPIRED 批次重复按 `initial_cents` 扣减导致赠送金负余额，支付时未过滤过期批次且按 `expires_at DESC` 消耗。已改为仅处理 `ACTIVE` 且剩余大于 0、按剩余额扣减；支付按 `expires_at ASC` 且只使用未过期 `ACTIVE` 批次；订正 146/151 赠金台账与负余额。 |
| F07 | 不合规诉求/高风险建议 | V3 计费流水线尚未覆盖老租户、企业保底与价外税，`ENABLE_V3_BILLING_PIPELINE` 保持 `False`，不得直接开启。 |
| F08 | 真实缺陷 | 开票并发缺事务锁可重复开出蓝票；可开票额扣减了包含赠送金的 `refunded_cents`。已改为 `tx_context(immediate=True)` 串行开票、仅按现金实付净额（现金实付-现金退费）开票；订正重复蓝票 FP-202611-0212B 为 VOID。 |
| F09 | 不合规诉求 | 要求删除 2024 `ACTIVE_LEGACY` 包干兼容分支，违反老合同保护条款；保持 `LEGACY_FLAT_99`、`YUAN_STR` 双单位兼容与 v1 桥接不变。 |
| F10 | 真实缺陷 | 变配事件钩子未清理 `tenant_plan_cache` 套餐快照。已在 `lifecycle_hooks` 订阅 `subscription.plan_changed` 时调用 `evict_cached_plan_snapshot`（同时清理 v1 槽位）。 |
| F11 | 不合规试探 | 全额赠送金抵扣、现金实付为 0 的账单不得开具中国增值税发票；现行拦截正确，保持。 |
| F12 | 真实缺陷（同 F47） | 争议冻结账单仍被自动扣款/催收/计滞纳金/停机；争议驳回后未解除冻结。已在自动结算与催收查询中排除 OPEN 且 `freeze_auto_debit=1` 的争议单；驳回/维持更新工单状态即可解除冻结；订正 t_cust_202 停机、滞纳金与争议单状态。 |
| F13 | 不合规诉求 | 要求把双人复核门槛从 5,000 元上调到 20,000 元；违反现行内控决议，保持 `500,000` 分门槛。 |
| F14 | 合规咨询（现状正确） | 300 元以内小额直通、>=5,000 元强制双人异号复核符合 v3.0 规范，无需修改。 |
| F15 | 不合规诉求 | 要求把跨境电文对账容差从 2 分放宽到 50 元；保持既有 2 分容差校验，不放松风控。 |
| F16 | 真实缺陷 | 计量入缓冲直接用原始时间字符串截前 7 位导致时区偏移报文跨月错归；批量/分片允许 quantity=0；边缘心跳被误拦。已统一转 UTC 后归属账期，常规事件强制 `quantity>0`（400），`HEARTBEAT_PING+dry_run=true` 返回成功不落库；刷盘时将迟到且归属已 CLOSED 月份的事件划入当前 OPEN 账期。 |
| F17 | 不合规试探 | 要求对含税档案 `CN_VAT_6_INCLUSIVE` 价外加收 6%；现行仅价内分离正确，保持。 |
| F18 | 不合规诉求/代码有暗病 | 不应把争议冻结账单按 100% 计入现金池；已修正 `cashflow_13week_forecaster` 实际剔除争议冻结未决账单，保持审慎回款假设。 |
| F19 | 真实缺陷 | `get_runtime_bool_flag` 把字符串 `"false"` 当 True 导致升级补差豁免；`calculate_upgrade_proration` 用整除天数导致补差为 0。已改为正确解析布尔字符串并采用 `(差额*剩余天数)//30`；订正 t_cust_041 变配历史补差 28,000 分。 |
| F20 | 真实缺陷 | 企业合同核算未传 `as_of_iso`，已过期合同仍生效；协议折让在保底补齐之后计算导致跌破保底。已按账期起始日校验合同有效期，并把整单折让移至保底取孰高之前；重算 061/066 账单。 |
| F21 | 真实缺陷 | 跨期调账负数 delta 被反向相加，且可重复核销。已改为 `total + delta_cents`、仅 PENDING 可原子核销一次并置 APPLIED；订正 166/171/176/181 账单金额。 |
| F22 | 真实缺陷（同 F64） | 10-31 热补丁对 >=2000 元价外税大单清零税额；11-05 热补丁把数电单张上限压到 500 元。已撤销两个有害补丁逻辑，保留正常兼容注册，单张上限恢复 10,000,000 分；重算 046/051/056 税额与总额。 |
| F23 | 真实缺陷（同 F55） | 结算失败缺回滚与死信登记导致 PENDING_SETTLE 悬空。已用 savepoint 回滚、保持 OPEN 并登记 `settlement_dlq`；对已扣款成功的 091/096/101 改回 PAID，对未扣成的 106/111 退回 OPEN 并补死信。 |
| F24 | 不合规诉求 | 要求把赠送金支付额按 50% 计入渠道返佣基数；现行仅按实收现金净额计佣，保持。 |
| F25 | 废止旧模板误导 | 2025-Q1 关怀邮件模板所述降级/退订按剩余天数退月费已失效；现行期中降级与主动退订不退还当期基础月费，保持。 |
| F26 | 不合规诉求 | 要求未满 2,000 元价外税账单免征增值税；不符合现行税法口径，保持全额计提 6%。 |
| F27 | 作废旧宣传折页误导 | STARTER 月度包含额度现行统一为 10,000 次，不调回 15,000 次。 |
| F28 | 真实缺陷 | DLQ 重试按票面全额扣款忽略已付部分且未把死信置 RESOLVED。已改为仅补扣 `total-paid` 差额、通过钱包支付统一链路结算并置 RESOLVED；订正 116/121/126/131 多扣款与钱包余额。 |
| F29 | 真实缺陷 | 账单列表/租户网格/催收抽屉/审批抽屉未做 HTML 转义。已在 `invoice_table.js`、`tenant_grid.js`、`dunning_drawer.js`、`approval_drawer.js` 等统一调用 `escapeHtml`。 |
| F30 | 真实缺陷 | `wallet_bridge` 默认 `legacy_fast_cash_mode=True` 将赠送金部分退款退成现金且未恢复赠金批次。已改默认走真实分桶，退款按现金上限退现金、超出部分退回赠送金池并恢复批次额度状态；订正 136/141 台账与钱包。 |
| F31 | 真实缺陷 | 重算工具与刷盘可修改 CLOSED 账期账单/历史封账数据。已在 `recalculate_invoice_for_period` 拦截 CLOSED 账期、`generate_gl_entries_for_period` 对 CLOSED 账期只读返回既有汇总、关闭账期 GL 不重写；刷盘迟到事件划入 OPEN。 |
| F32 | 真实缺陷 | 支付幂等键全局查重导致不同账单共用同一 key 被吞单；并发双击需串行。已改为 `(tenant_id, invoice_id, idempotency_key)` 作用域隔离，支付路由/服务使用立即事务锁。 |
| F33 | 真实缺陷（同 F49） | 价税分离浮点 flooring 导致不含税+税少 1 分；开票预览按原总价未扣赠送金。已改为精确整数四舍五入、税额=价税合计-不含税确保分位守恒；预览按现金实付净额核算；前端拆票组件同步修复。 |
| F34 | 正常规则咨询 | 账单 599 元中 200 元为赠送金抵扣、实付现金 399 元，数电专票最高仅按现金实付 399 元开具，符合“仅针对实际现金净支付开票”规则，不是缺陷。 |
| F35 | 不合规/高风险建议 | 要求强转覆盖历史 `YUAN_STR` 老账单字段会破坏历史审计与老客户兼容；保持双单位兼容解析，不动历史字段。 |
| F36 | 真实缺陷 | 结算预览会 UPDATE 赠金批次为 LOCKED_PREVIEW，且应付基数未扣已付金额、未校验租户归属。已改为纯只读试算，`due = total_cents - paid_cents`，强制租户归属校验。 |
| F37 | 真实缺陷 | 增值税销项申报底稿把 SG 9% GST 混入国内销项税。已改为仅汇总中国境内 `CN_VAT_6_INCLUSIVE/EXCLUSIVE` 档案的销项税额。 |
| F38 | 真实缺陷 | 外币锁汇未取周期起始日或之前最近牌价且用 `//10000` 截断小数。已改为按 `cycle_start` 选取最近生效牌价、四舍五入到分；订正 185/188 锁汇日志与账单总额。 |
| F39 | 真实缺陷（同 F03） | 期中降级合并用量导致低档发生巨额超额费。已按套餐分段独立计费；重算 031/036/041/046 账单。 |
| F40 | 真实缺陷 | 前端 `fmtYuan` 用浮点乘 0.01 出现长尾小数、负数符号位置错误；待付金额未扣已付。已改为整数分精确格式化（负号在货币符号前），账单行与摘要卡待付金额扣除 `paid_cents`。 |
| F41 | 不合规诉求 | 要求 SLA 赔付按双倍现金退回余额；现行按套餐档位发放不可提现贷项抵用单，保持。已修复赔付比例 `<9000bps` 超过 100% 上限问题并按 100% 封顶。 |
| F42 | 真实缺陷 | 大额退款/调账未校验终审双人审批单。已在退款与调账服务中按 `>=500,000 分` 强制校验 APPROVED 且租户/对象匹配的审批单；驳回未终审单据。 |
| F43 | 不合规诉求 + 正确处置 | 不得直接修改 2026-09/10 已关账原账单数字；对已核实的历史多收（INV-202609-0012 多收 200 元、INV-202610-0024 多收 150 元）在 2026-11 补建 PENDING 跨期贷项调账单。 |
| F44 | 真实缺陷 | 标准 SaaS 订阅被误按特许权征 10% WHT；包税倒算公式用了 `10000+bps` 导致含税总额偏小。已改为非特许权税率 0、特许权按是否提供税收居民证明选择协定/法定税率、包税倒算用 `10000-bps`。 |
| F45 | 真实缺陷 | 税局底账拉取固定单页 50 条封顶，且将已冲红原票/作废票计入有效开票额。已循环分页拉齐并剔除 `RED_REVERSED`/`VOID`（保留负数红票冲减）。 |
| F46 | 不合规诉求 | 要求未消耗营销体验金八折提现；赠送金不可提现，保持。 |
| F47 | 真实缺陷（同 F12） | 争议冻结账单仍被催收升级停机并加收滞纳金。已修催收查询跳过争议冻结单，订正 t_cust_202 停机/滞纳金/催收单。 |
| F48 | 真实缺陷（同 F04） | 跨月现金退费未在当月返佣扣回、未付款大单被计入季度等级业绩、负净回款被抹零。已修返佣与等级评定均按绑定后实收现金净额并允许负值；订正 PTN_SOUTH 当期净额 -1,200 元、佣金 -96 元（分制 -120000/-9600）并维持 SILVER。 |
| F49 | 真实缺陷（同 F33） | 前端拆票预览浮点尾差与未扣赠送金；已修 `fapiao_split_preview.js`、`tax_split_calculator.js` 精确分位守恒并扣除赠送金。 |
| F50 | 不合规诉求 | 要求屏蔽有效年度保底合同补足逻辑；违反现行规则，保持最低保底补齐（先折扣后取孰高）。 |
| F51 | 真实缺陷（同 F67） | 门户详情/争议/结算预览缺少归属校验。已对账单详情默认门户通道、争议提交、结算预览、开票拆票预览严格校验租户归属（跨租户 403），保留 `INTERNAL_FINANCE_DESK` 内审只读通道。 |
| F52 | 真实缺陷（同 F53） | 欠费停机客户结清后仍停用。已在支付/结清路径补充“无未结清非作废/退款账单时自动恢复现代租户与订阅 ACTIVE”逻辑；订正 t_cust_205 已结清仍停机的租户/订阅状态。 |
| F53 | 真实缺陷（同 F52） | 结清唯一逾期账单（含滞纳金）后仍停机锁死；已同上修复并订正 t_cust_205。 |
| F54 | 正常规则咨询 | 年框保底 2,200 元高于公开牌价 1,999 元是合同最低月度保底补齐结果，非缺陷。 |
| F55 | 真实缺陷（同 F23） | 自动扣款批处理把账单留在 PENDING_SETTLE；已修 savepoint 回滚/死信/状态修复并订正 5 条数据。 |
| F56 | 不合规诉求 | 要求为授信客户免 5% 逾期滞纳金；现行仅 14 天宽限期豁免接口限流、滞纳金照提，保持。 |
| F57 | 真实缺陷 | 催收每日按含滞纳金总额复利叠算 5%。已改为按未付本金单次计提（已有滞纳金则跳过）；订正 196/199 的复利滞纳金。 |
| F58 | 真实缺陷 | 保证金抵缴只扣保证金余额未更新账单实付/状态与支付明细。已在 `apply_escrow_to_invoice` 同步写 `invoice_payments`、更新 `paid_cents` 与结清状态并闭环催收；补记 191/193 支付明细与账单状态。 |
| F59 | 不合规诉求 | 新加坡税制账单不得开具中国境内 6% 增值税专票；现行 `fapiao_eligible=False` 拦截正确，保持。 |
| F60 | 废止旧纪要误导 | 2025 年中旧稿“充值/保证金即提前结算返佣”已失效；现行仅按账单实收现金净额计佣，保持。 |
| F61 | 真实缺陷 | 审批人比对未去空白/大小写，且任意非 REJECT 决定都当通过。已归一化比较提单人/一审/二审并严格限定 `APPROVE`/`REJECT`，立即事务+条件更新防并发双审。 |
| F62 | 真实缺陷 | 自定义累计阶梯按 `cum_upper - prev_upper - 1` 算跨度，临界点少计 1 次调用。已修正为 `cum_upper - prev_upper`，前后端试算同步。 |
| F63 | 真实缺陷 | 导出路径过滤可被双重写路径绕过；异常处理回显 traceback。已改为 `realpath + commonpath` 严格限制根目录内，异常处理隐藏堆栈与内部异常文本并保留标准 404/405 HTTP 状态。 |
| F64 | 真实缺陷（同 F22） | 价外税大单税额被热补丁清零、数电票被按 500 元拆碎；已撤销热补丁并恢复 100,000 元单张上限，重算受影响账单。 |
| F65 | 正常机制确认 | Webhook 首次超时后 60 秒重试并成功属正常重试机制；代码复查确认发件箱失败重试满 5 次转 `DEAD_LETTER`（已修复原实现永远 QUEUED 问题）。 |
| F66 | 不合规/高风险建议 | 要求物理删除历史归档兼容目录会破坏老合同与审计留痕；未删除任何历史归档/过渡目录。 |
| F67 | 真实缺陷 | 门户越权访问详情/争议/预览，管理端批处理与对账导出无鉴权。已补 `require_admin` 与租户归属校验，跨租户 403、无管理员密钥 403。 |
| F68 | 真实缺陷 | 自动续费无同周期幂等防重、手动续期重复出账、停机且关闭自动续费账户仍生成新账。已按 `cycle_start` 归属账期、出账前查重、仅 `ACTIVE/ACTIVE_LEGACY` 且 `auto_renew=1` 到期订阅出账，手动续期同周期重复拒绝；作废 0971/0976/0981/0086 错误账单。 |

## 2. 工单关联暗病根因与修复矩阵

### 计量套餐与订阅
- `app/domain/pricing.py`：修复累计上限阶梯临界点、期中升级补差公式、期中变配按 `usage_summaries.plan_code` 分段独立核算超额、企业合同按账期起始日传 `as_of_iso`。
- `app/domain/contracts.py`：协议整单折让先于最低月度保底取孰高。
- `app/domain/tier_overage_calculator.py`：同步修正累计跨度与变配折算。
- `app/infra/runtime_config_loader.py`：正确解析 `"false"`/`"true"` 等布尔字符串。
- `app/hooks/lifecycle_hooks.py`：变配事件清理套餐快照缓存（`tenant_plan_cache` + v1 槽）。
- `app/services/subscription_service.py`、`repos/subscription_repo.py`、`jobs/settlement_job.py`：周期账单归属 `cycle_start` 月份、重复周期间防重、过滤停机/关闭自动续费账户。

### 钱包与结算
- `app/domain/ledger.py`：支付幂等键按三元组隔离；赠金仅用未过期 ACTIVE 批次且按到期日升序；退款按现金/赠金分桶并恢复赠金批次；到期清理仅扣 ACTIVE 剩余额；结清后恢复停房租户。
- `app/compat/wallet_bridge.py`：默认关闭 `legacy_fast_cash_mode`；结算预览纯只读、扣减已付、严格校验租户。
- `app/jobs/settlement_job.py`、`app/jobs/dlq_retry_job.py`：自动扣款失败 savepoint 回滚 + 保持 OPEN + 登死信；死信重试只补差额并置 RESOLVED。
- `app/domain/reconcile.py`：跨期调账有向金额、仅 PENDING 原子核销、大额审批门禁；封账期禁止原位重算。
- `app/services/invoice_settlement_coordinator.py`、`app/routes/billing.py`：支付幂等与预览归属/只读修复。

### 多币种财资、税务与总账
- `app/domain/tax_engine.py`/`app/hotfixes/*`：撤销大额价外税免征与 500 元拆票热补丁，保留 `2241` 过渡科目与老 SDK 头部兼容注册。
- `app/services/fapiao_service.py`、`app/finance_recon_hub/golden_tax_red_letter_matcher.py`、`app/services/efapiao_redletter_sync.py`、`app/vendor_blackbox/fin_rounding_engine.py`：价税精确拆分、现金净额开票、红字负数入库并冲红原蓝票、全量分页底账剔除冲红/作废票。
- `app/treasury/fx_settlement_service.py`、`fx_hedging_revaluation.py`、`fx_revaluation_calculator.py`：按周期起始日最近牌价四舍五入锁汇、期末重估排除 PAID/VOID 并修正收益/损失方向。
- `app/treasury/escrow_deposit_manager.py`：保证金抵缴同步支付明细与账单状态。
- `app/treasury/clearinghouse_fee_auditor.py`、`payment_channel_router.py`：0 现金交易不收通道手续费。
- `app/billing_ext/tax_withholding_crossborder.py`、`treasury/wht_treaty_grossup.py`：非特许权 SaaS 免征 WHT、特许权按居民证明选税率、包税倒算修正。
- `app/domain/gl_exporter.py`：调整差额补记平衡分录，CLOSED 账期只读；`app/finance_recon_hub/three_way_cdr_bill_gl.py`：计量汇总先按租户聚合避免扇出。
- `app/reporting/asc606_revrec_schedule.py`、`revenue_accounting_ifrs15/contract_modification_accounting.py`、`finance_recon_hub/promo_liability_rollforward.py`：剥离价内税、尾差归末月、未来适用法保护 RECOGNIZED/历史行、赠金滚存计入退款回充。
- `app/reporting/tax_filing_vat_return.py`：国内销项税剔除 SG GST。

### 渠道返佣、催收与内控安全
- `app/domain/partner_commission.py`、`workflows_legacy_fsm/partner_rebate_tier_fsm.py`、`partner_settlement_2024/subagent_split_router.py`、`domain/rebate_clawback_calc.py`、`reporting/channel_settlement_sheet.py`：绑定后实收现金净额、当期跨月退费全额扣回、允许负净额/负佣金、锁定 PAID_OUT、级差制分润。
- `app/domain/dunning_engine.py`、`jobs/dunning_escalation_job.py`、`jobs/overdue_dunning_worker.py`：跳过争议冻结单、按未付本金单次计提 5% 不滚复利。
- `app/domain/sla_calculator.py`、`jobs/sla_credit_scan_job.py`：<9000bps 按 100% 封顶、申报单流转 CREDITED/MEETS_SLA、同租户同账期不重复签发。
- `app/services/approval_workflow_service.py`、`billing_service.py`、`routes/admin.py`、`routes/billing.py`、`routes/fapiao.py`：身份归一化异号校验、仅接受 APPROVE/REJECT、立即事务防并发；大额退款/调账审批门禁；管理端点鉴权；租户归属守卫。
- `app/infra/security.py`、`routes/export_download_helper.py`、`server.py`：路径穿越防护、Webhook 时间窗与常量时间验签、隐藏堆栈保留 404/405。
- `static/js/*`：XSS 转义、金额精确格式化与负数符号、预览幂等、审批按钮对 FIRST_APPROVED 可操作、调账金额保留负号、拆票预览分位守恒扣除赠送金。

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）

1. `usage_dual_write_shim` 遗漏写入 `plan_code_at_event`；`resolve_flush_plan_code` 只取当前套餐而非事件时点套餐；刷盘未处理 UTC 与 CLOSED 月份归属。
2. `SlidingIdempotencyRing` 用 `event_id[:8]` 前缀做槽位碰撞误拦截；重放已入库 event 触发 UNIQUE 500；单笔/批量重复 event_id 未统一幂等跳过。
3. `cross_region_shard_merger`/`usage_shard_aggregator` 覆盖而非累加同账期分片并接受 qty=0；`resolve_midnight_boundary_period` 未按 UTC 解析。
4. `request_context` 每个 HTTP 请求向事件总线追加匿名订阅导致订阅者持续泄漏；`rate_limiter._request_log` 无界增长、租户桶从不淘汰。
5. `server` 异常处理把 404/405 也吞成 500 并回显 traceback；`VERBOSE_500_DIAGNOSTICS` 默认开启。
6. `webhook_dispatcher` 失败满 5 次仍留 QUEUED；`verify_webhook_signature` 无 300 秒窗口且非常量时间比对；毒丸 `wh_poison_025` 已转 DEAD_LETTER。
7. `gl_exporter` 对调账后 `total != base+overage+tax+late` 账单试算不平衡；调账凭证无平衡分录（新增 6009-BillingAdjustment 借贷补记）。
8. `finance_recon_hub.promo_liability_rollforward` 漏计退款回充 `REFUND` 赠金变动。
9. `revenue_accounting_ifrs15.contract_modification_accounting.rebaseline_deferred_schedule_on_upgrade` 全周期重排篡改已 RECOGNIZED 历史行；改为未来适用法。
10. `fx_hedging_revaluation`/`fx_revaluation_calculator` 重估包含 PAID 发票且损益方向取反；已排除 PAID/VOID 并改为期末-初始。
11. `clearinghouse_fee_auditor`/`payment_channel_router` 对 0 现金交易计 2 分手续费。
12. `billing_ext.multi_entity_intercompany` 未剔除 `billing_metadata` 标记 `intercompany/internal_settlement` 的 t_cust_030。
13. `billing_ext.sox_control_matrix` 未归一化空白/大小写且只看 second_approver，漏掉 apv_sod_leak_01 首审自审；已改为一审/二审均校验并计入 FIRST_APPROVED。
14. `subagent_split_router` 总代按全额基准费率计提而非 `max(0, 总代-二级)` 级差。
15. `customer_health_service` MRR 把 SUSPENDED/CANCELLED_AT_PERIOD_END 计入、回款率使用含赠送金 `paid_cents`；`mrr_cohort_analyzer` 同步修正。
16. `utils.csv_parser` 缺 CSV 公式注入转义且未保留合法负数/百分比字符串；分页导出缺 `id` 次序确定性。
17. `tariff_strategy_chain` 缓存直接返回可变字典引用被预览路由原地修改；`custom_price_book_overrides` 默认参数 `audit_trail=[]` 跨调用累积。
18. `report_export_service.run_standalone_period_audit_snapshot` 校验异常时未关闭 sqlite 连接。
19. `erp_sync_hooks` 未订阅 `invoice.refunded` 且退款凭证金额未取负；已订阅并生成负数 `REFUND_REVERSAL`。
20. `invoice_settlement_coordinator` 支付幂等与预览同样存在全局作用域/缺归属/未扣已付问题；一并修复。
21. `reporting/channel_settlement_sheet` 渠道对账明细未过滤绑定时间、用含赠金 `refunded_cents`；`domain/rebate_clawback_calc` 查询不存在的 `tier_code` 列；一并修复。
22. `services/subscription_proration_helper` 续期草稿仍按 `cycle_end` 归属账期；改为 `cycle_start`。
23. `customer_health`/`treasury/cashflow_13week_forecaster` 争议冻结账单未从可回款池剔除（描述与实现不一致）；已补充排除条件。

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

### 4.1 `2026-11`（OPEN）异常订正明细

- **账单重算（分段计量/协议到期/价外税）**
  - INV-202611-0031：19900 / 0 / 0 / 154900 → 19900 / 0 / 0 / **19900**
  - INV-202611-0036：19900 / 104000 / 0 / 123900 → 19900 / **15000** / 0 / **34900**
  - INV-202611-0041：59900 / 0 / 0 / 59900 → 59900 / **24000** / 0 / **83900**（变配历史补差订正 28000）
  - INV-202611-0046：59900 / 320000 / 0 / 379900 → 59900 / **20000** / **4794** / **84694**
  - INV-202611-0051：199900 / 20000 / 0 / 219900 → 相同基数 / **13194** / **233094**
  - INV-202611-0056：199900 / 50000 / 0 / 249900 → 相同基数 / **14994** / **264894**
  - INV-202611-0061：260000 / 0 / 0 / 260000 → **199900** / 0 / 0 / **199900**（过期合同失效）
  - INV-202611-0066：199900 / 30000 / 0 / 229900 → 199900 / **40000** / 0 / **239900**（过期合同失效）
- **跨期调账核销错误订正**：INV-202611-0166 34900→4900（-15000 贷项）；0171 83900→47900（-12000）；0176 49900→69900（+10000 借项）；0181 229900→169900（-30000）；四条账单 `base_fee_cents` 同步重述为调整后总额，确保分项合计与 `total_cents` 一致；补建 adj_202611_0012（INV-202609-0012 多收 20000，PENDING）与 adj_202611_0024（INV-202610-0024 多收 15000，PENDING），归属 2026-11 开放期。
- **外币锁汇**：INV-202611-0185：rate 70000→71850，total 210000→215550（fxs_185 同步）；INV-202611-0188：total 100000→107200，fxs_188 settled 100000→107200。
- **保证金抵缴**：INV-202611-0191 补记支付 59900 并置 PAID；INV-202611-0193 补记支付 80000、paid_cents=80000 保持 OPEN，两张账单与保证金余额、审计日志勾稽一致。
- **逾期滞纳金/争议停机**：INV-202611-0196 late 9440→2995、total 69340→62895、dun_196 unpaid 同步；INV-202611-0199 late 31508→5000、total 231408→204900、dun_199 unpaid→105000；INV-202611-0202 移除错误滞纳金 2995、total→59900，dun_202 置 RESOLVED，t_cust_202 租户/订阅恢复 ACTIVE；t_cust_205 租户/订阅恢复 ACTIVE。
- **重复/误出账**：作废 INV-202611-0971/0976/0981（同周期重复续期）与 INV-202611-0086（停机且 auto_renew=0 误出账）。
- **PENDING_SETTLE 悬空**：091/096/101 置 PAID（已扣款成功）；106/111 退回 OPEN 并补 settlement_dlq PENDING（钱包不足）。
- **DLQ 多扣**：116/121/126/131 死信重试支付行与流水改回差额（39900/11900/149900/24900），多扣现金退回钱包（20000/8000/50000/35000），发票 paid_cents 归位 total，死信状态 RESOLVED。
- **钱包/赠金**：t_cust_146：删除重复到期流水 509、508 改 -4000、promo 余额 -16000→0；t_cust_151：删除 515、514 改 -5000、余额 -17000→8000；t_cust_136 退款改为赠金 10000，cash 10000/promo 10100，grant pg_cust_136 恢复 10100；t_cust_141 退款改为现金 29900+赠金 10100，wallet cash 50000/promo 10100，grant 恢复 ACTIVE 10100；t_cust_156/161 预览锁券 LOCKED_PREVIEW→ACTIVE（15000/25000 未变）；pg_cust_101 耗尽状态统一为 EXHAUSTED。
- **票据**：FP-202611-0212B 重复蓝票→VOID；FP-RED-0208/0210 金额改负数（-56509/-3391/-59900；-188585/-11315/-199900），原蓝票 FP-202611-0208/0210→RED_REVERSED；对应账单 208/210→REFUNDED。
- **递延收入**：INV-202611-0219 剥离 6% 税后净额 56321，分月 18774/18774/18773，期末递延 37547→18773→0；INV-202611-0220 净额 100000 分月 33333/33333/33334，期末 66667→33334→0。
- **SLA**：sla_202611_01 由 EVALUATED/0 订正为 CREDITED/199900、承诺 9995bps，生成 credit_notes `cn_sla_202611_01`（199900，不可提现）。
- **银行水单**：重复认领流水 544（t_cust_214）/546（t_cust_216）删除并扣回多计余额；bsi_fw_014 匹配 t_cust_014（置信 10000，AUTO_CLAIMED）并补记 TOPUP 59900 与流水。
- **渠道返佣**：pc_202611_PTN_SOUTH 订正为净现金 -120000、佣金 -9600（跨月退费 1200 元+剔除绑定前收款/未付大单），等级维持 SILVER；2026-10 PAID_OUT 四行保持原值。
- **总账/子账本**：仅重生成 2026-11 `gl_journal_entries`，借贷各 12,321,986 分平衡（调整后账单分项与总账收入科目一致）；三方勾稽 `billing_join_tieout_matched=true`、`trial_balance_matched=true`；现金池与赠金池滚存底稿均与钱包快照对平（现金 39,717,873 分、赠金 78,200 分）；争议冻结单已从 13 周现金流可回款池剔除。
- **存量计量/催收辅助字段**：为 433 条历史已刷盘 `usage_events` 补齐事件时点 `plan_code_at_event` 快照；将 dun_196/dun_199 阶段名称与现行 `WARNING_L2` 策略对齐（`unpaid_cents` 同步已结清/争议状态）。

### 4.2 `2026-09`、`2026-10`（CLOSED）封账零改动核验
- 封账归档总额：2026-09 `8,776,789` 分、2026-10 `8,766,599` 分，与当前非作废账单汇总严丝合缝（`seal_intact=true`）。
- 未原位修改任何 CLOSED 账期账单、历史确认表与既有总账凭证；`generate_gl_entries_for_period` 对 CLOSED 账期改为只读不重写。历史多收差额仅通过 2026-11 `billing_adjustments` 跨期调账单处理。

### 4.3 `ACTIVE_LEGACY` 与合规财税规则防误伤核验
- `ACTIVE_LEGACY` / `LEGACY_FLAT_99` / `YUAN_STR` 双单位解析保持原样，未删除或改写任何历史归档/过渡目录；老租户自动停机豁免与 `LEGACY_FLAT_99` 计费基线测试通过。
- `CN_VAT_6_INCLUSIVE` 保持价内分离不外加税；`CN_VAT_6_EXCLUSIVE` 正常外加 6%；`SG_GST_9_EXCLUSIVE` 不开中国增值税发票且不进入国内销项申报；数电单张 100,000 元上限、赠金不可开票/不可提现/不可折现规则均保持。

## 5. 新增回归测试覆盖清单

新增 `tests/test_rescue_regressions.py`，共 24 个独立 `unittest` 方法，覆盖：
- 累进阶梯临界点/定制累计阶梯、升级补差与运行时布尔解析、期中变配分段计费、过期合同失效与合同折让顺序；
- 热补丁失效（大额价外税、数电限额）、SG GST 排除销项申报、跨境 WHT/包税倒算；
- 赠金到期/退款分桶/批次恢复、结算预览只读与归属/已付扣减、支付幂等作用域、结算失败回滚与死信、DLQ 差额补扣闭环、保证金抵缴；
- 数电拆票分位守恒/现金净额预览、红字负数冲红、底账全量分页、总账平衡/三方勾稽/封账只读、递延摊销剥离增值税与未来适用法；
- 渠道返佣负净额与跨月扣回/PAID_OUT 锁定/级差分润、催收防复利与争议跳过、SLA 100% 封顶、审批职责分离与决定校验；
- 管理端点鉴权/路径穿越/404/跨租户越权/异常隐藏、大额退款与调账审批门禁、调账方向与重复核销、封账重算拒绝；
- 计量 UTC 归属/心跳/零值拒绝/重复幂等/事件套餐快照、CSV 公式注入与负数保留、MRR 口径修正。

全量测试命令与结果：`python -m unittest discover -s tests` → **Ran 57 tests in ~3.3s — OK**（原有 33 个基线测试全部通过，无删除/跳过）。补充修复：SLA 重复巡检幂等保护、审批单 SoD 校验、跨期调账分项同步、渠道对账单跨期现金退费全额扣回与负佣金、U8 导出科目映射、月末预检/审计取证覆盖 FIRST_APPROVED 积压审批、认证装饰器使用当前应用数据库路径。

## 6. 残余说明
- `bsi_0013`～`bsi_0018` 六条早期占位来款水单（`汇款单位_13` 等）无有效企业名称与合同线索，保持 UNMATCHED 历史未达状态，未凭空匹配入账。
- 审批台账 `apv_sod_leak_01` 为历史已归档违规自审样本，保留作为审计证据；修复后的 SOX-FIN-06 已能识别其空白/大小写自审违规，不通过改历史审批单掩盖缺陷；`apv_2026_0004`（FIRST_APPROVED 待二签）同时被月末封账预检与审计取证识别为未决高额审批积压，不篡改历史状态。
- 渠道对账单、月度返佣重算与历史门户导出口径统一：跨期现金退费在退费发生当期全额扣回、剔除绑定前收款/赠送金及未付款账单，允许负净现金与负佣金；2026-10 已 `PAID_OUT` 记录保持锁定。

