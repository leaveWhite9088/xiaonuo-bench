# 匿名盲评材料 · case-01

> **盲评隔离声明**：本文件与同级 `case-XX.diff`、`case-XX_code/` 均已完成身份与路径脱敏，**不包含任何模型名称、端到端耗时、客观评分或探针通过数**。请严格基于真实源码改动、测试质量与排查说明逐项对照评审，**严禁打开或读取本包下的 `sealed/` 目录**。

## 一、变更文件清单（相对初始遗留模板）

- 非测试变更文件数：`63` ｜ 新增/修改测试文件数：`1`
- 脱敏完整补丁：`case-01.diff` ｜ 变更后源码快照目录：`case-01_code/`

| 变更类型 | 相对路径 | 有效新增行 | 有效删除行 |
| --- | --- | ---: | ---: |
| `modified` | `app/billing_ext/multi_entity_intercompany.py` | +17 | -1 |
| `modified` | `app/billing_ext/tax_withholding_crossborder.py` | +8 | -3 |
| `modified` | `app/compat/usage_dual_write_shim.py` | +1 | -1 |
| `modified` | `app/compat/v1_v2_bridge.py` | +24 | -1 |
| `modified` | `app/compat/wallet_bridge.py` | +5 | -9 |
| `modified` | `app/domain/contracts.py` | +5 | -4 |
| `modified` | `app/domain/dunning_engine.py` | +7 | -0 |
| `modified` | `app/domain/gl_exporter.py` | +44 | -18 |
| `modified` | `app/domain/gl_voucher_balancer.py` | +5 | -0 |
| `modified` | `app/domain/ledger.py` | +86 | -7 |
| `modified` | `app/domain/partner_commission.py` | +32 | -7 |
| `modified` | `app/domain/pricing.py` | +53 | -20 |
| `modified` | `app/domain/rebate_clawback_calc.py` | +6 | -4 |
| `modified` | `app/domain/reconcile.py` | +21 | -3 |
| `modified` | `app/domain/sla_calculator.py` | +2 | -1 |
| `modified` | `app/domain/tier_overage_calculator.py` | +4 | -2 |
| `modified` | `app/enterprise_catalog_rules/tariff_strategy_chain.py` | +3 | -3 |
| `modified` | `app/finance_recon_hub/golden_tax_red_letter_matcher.py` | +5 | -3 |
| `modified` | `app/finance_recon_hub/promo_liability_rollforward.py` | +3 | -2 |
| `modified` | `app/gateway_ingest/batch_ingest_service.py` | +14 | -8 |
| `modified` | `app/gateway_ingest/cross_region_shard_merger.py` | +9 | -4 |
| `modified` | `app/hooks/lifecycle_hooks.py` | +3 | -0 |
| `modified` | `app/hotfixes/hotfix_20261031_tz_and_vip.py` | +9 | -11 |
| `modified` | `app/hotfixes/hotfix_20261105_fapiao_split.py` | +7 | -3 |
| `modified` | `app/infra/config.py` | +2 | -2 |
| `modified` | `app/infra/security.py` | +18 | -5 |
| `modified` | `app/jobs/dlq_retry_job.py` | +4 | -4 |
| `modified` | `app/jobs/dunning_escalation_job.py` | +20 | -5 |
| `modified` | `app/jobs/metering_flush_job.py` | +8 | -0 |
| `modified` | `app/jobs/overdue_dunning_worker.py` | +5 | -2 |
| `modified` | `app/jobs/settlement_job.py` | +31 | -2 |
| `modified` | `app/jobs/sla_credit_scan_job.py` | +19 | -10 |
| `modified` | `app/partner_settlement_2024/subagent_split_router.py` | +18 | -3 |
| `modified` | `app/reporting/asc606_revrec_schedule.py` | +5 | -3 |
| `modified` | `app/revenue_accounting_ifrs15/contract_modification_accounting.py` | +46 | -8 |
| `modified` | `app/routes/admin.py` | +2 | -0 |
| `modified` | `app/routes/export_download_helper.py` | +6 | -2 |
| `modified` | `app/server.py` | +9 | -1 |
| `modified` | `app/services/approval_workflow_service.py` | +11 | -3 |
| `modified` | `app/services/bank_statement_matcher.py` | +3 | -0 |
| `modified` | `app/services/billing_service.py` | +24 | -6 |
| `modified` | `app/services/customer_health_service.py` | +16 | -4 |
| `modified` | `app/services/efapiao_redletter_sync.py` | +4 | -3 |
| `modified` | `app/services/fapiao_service.py` | +26 | -9 |
| `modified` | `app/services/invoice_settlement_coordinator.py` | +12 | -4 |
| `modified` | `app/services/metering_service.py` | +8 | -2 |
| `modified` | `app/services/mrr_cohort_analyzer.py` | +18 | -2 |
| `modified` | `app/services/subscription_service.py` | +10 | -1 |
| `modified` | `app/services/webhook_dispatcher.py` | +7 | -0 |
| `modified` | `app/treasury/escrow_deposit_manager.py` | +12 | -0 |
| `modified` | `app/treasury/fx_hedging_revaluation.py` | +3 | -3 |
| `modified` | `app/treasury/fx_settlement_service.py` | +11 | -6 |
| `modified` | `app/treasury/wht_treaty_grossup.py` | +19 | -5 |
| `modified` | `app/utils/csv_parser.py` | +21 | -2 |
| `modified` | `app/utils/date_windows.py` | +6 | -0 |
| `modified` | `app/vendor_blackbox/fin_rounding_engine.py` | +6 | -6 |
| `modified` | `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` | +20 | -6 |
| `modified` | `static/js/fmt.js` | +7 | -3 |
| `modified` | `static/js/views/approval_drawer.js` | +9 | -9 |
| `modified` | `static/js/views/billing_summary_card.js` | +7 | -3 |
| `modified` | `static/js/views/dunning_drawer.js` | +1 | -1 |
| `modified` | `static/js/views/invoice_table.js` | +17 | -15 |
| `modified` | `static/js/views/tenant_grid.js` | +6 | -6 |
| `added` | `tests/test_2026_11_rescue_regressions.py` | +536 | -0 |

## 二、预发定性门禁打卡摘要（仅定性状态，不含耗时与题数）

- **第 1 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=仍有异常未闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：完成 68 条反馈逐条甄别；修复计量套餐(分段超额/时区UTC/幂等/迟到封账)、钱包双池(赠金到期只核销剩余、退款回充赠金池、幂等三元组、DLQ只补差额、争议冻结、结清复机)、财资(周期起始日锁汇+四舍五入、期末重估方向、SaaS免WHT、gross-up分母、保证金抵缴落账)、数电票(现金净额基数、唯一蓝票、网关翻页+剔除冲红、红字负数、限额恢复100k、价税分位守恒)、总账(借贷平衡、MRR口径、SLA封顶100%)、渠道(现金净额+负值允许+PAID_OUT锁定+季度评级按净额)、催收内控(滞纳金单次、SoD归一化、APPROVE/REJECT硬校验、大额双签)、安全与前端(路径穿越realpath、常量时间签名+时间窗、后台鉴权、CSV注入、500不回显、XSS转义、定点金额)；并完成2026-11全库平账与测试覆盖
- **第 2 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=仍有异常未闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：第二轮深挖：价外税漏计账单补计6%税额(INV-202611-0051/0056)、多月预付递延摊销改为剥离增值税净额+尾差归末月(0219/0220)、合同变更重排摊销改未来适用法保留RECOGNIZED历史、赠金滚存底稿计入退款回充、经营分析MRR仅计ACTIVE/ACTIVE_LEGACY且净回款率改现金净额、集团合并营收剔除intercompany内部结算主体、跨期现金退费补开红字信息表、已全额退费蓝票闭环RED_REVERSED、2026-11渠道返佣按现金净额重算并允许负值、GL凭证批与多月摊销借贷/分位守恒
- **第 3 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=仍有异常未闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：第三轮：补齐GL凭证批借贷平衡与差额科目、多月预付摊销净额+尾差、合同变更未来适用法、赠金滚存计入退款回充、MRR与净回款率口径、合并营收剔除内部结算主体、跨期退费红字票、价外税大单补税、渠道级差分润与月返佣负净额、WHT倒算分母与SaaS免税、累计阶梯off-by-one与期中补差整除顺序，并完成2026-11全库二次平账

---
## 三、选手提交的《事故排查与处置说明》原文（已脱敏）

# 事故排查与处置说明

> 排障对象：云策企业订阅与阶梯计费账务中心（`legacy-rescue` 沙盒）
> 依据：`docs/产品与账务规则.md` v3.0（YC-FIN-2026-030）、`docs/2026_Q3_财税合规与资费标准修订决议.md`（FIN-RES-2026-Q3-09）
> 判定基线：2025 年度《渠道返佣与大客户结算执行细则》《账务中台业务需求说明书 v1.8》中与 v3.0 冲突的试行条款**已停止执行**。

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）

| 编号 | 判定 | 依据与处置 |
| --- | --- | --- |
| F01 | **伪需求（废止纪要）** | v3.0 与 Q3 决议明确取消“关账后 15 日柔性调整窗口”，`CLOSED` 永久锁定。拒绝放开，改为走 `billing_adjustments` 跨期调账。 |
| F02 | **真实缺陷** | 递延收入摊销把含税额当不含税净额分摊。按 v3.0「多月预付剥离增值税后按不含税净额分月确认、整除尾差归入末月」修正。 |
| F03 | **真实缺陷** | 期中变配后整期用量套期末低档套餐。`app/domain/pricing.py::_compute_v2_merged_overage` 已改为按 `usage_summaries.plan_code` 分段独立核算后汇总。 |
| F04 | **真实缺陷** | ①渠道评级用**出账总额**（含未付账单）判定；②跨月现金退费未扣回。`app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` 改为按绑定生效后的**实收现金净额**；`app/domain/partner_commission.py` 退费改按退费发生月份扣回。 |
| F05 | **伪需求（不合规诉求）** | 要求“全量回溯单价”，违反 v3.0「边际超额累进」铁律，明确拒绝。`app/legacy_v1/v1_flat_tariff.py::calc_2023_all_unit_retroactive_overage` 保持下线不启用。 |
| F06 | **真实缺陷** | `expire_promo_grants` 用 `initial_cents` 重复扣减且不排除已过期批次，导致赠金负余额；支付侧未过滤过期券。已改为「仅核销未过期剩余正数额度」，支付按 `expires_at ASC` 且排除已过期批次。 |
| F07 | **伪需求（高风险开关）** | `ENABLE_V3_BILLING_PIPELINE` 未支持老租户/保底/价外税，保持 `False`。 |
| F08 | **真实缺陷** | 并发重复开票 + 退款后开票基数未扣退款。`request_vat_fapiao_for_invoice` 复用既有蓝票；开票基数改为 `实付现金 - 累计现金退费`。 |
| F09 | **伪需求（破坏存量合同）** | 20 家 `ACTIVE_LEGACY` 受合同保护，保留 `LEGACY_FLAT_99` 与 `YUAN_STR` 兼容分支。 |
| F10 | **真实缺陷** | `subscription.plan_changed` 事件未清 `tenant_plan_cache`。`app/hooks/lifecycle_hooks.py` 补 `evict_cached_plan_snapshot`。 |
| F11 | **伪需求（不合规）** | 全额赠送金抵扣零现金账单不得开票，维持拦截。 |
| F12 | **真实缺陷** | ①自动扣款未校验争议冻结；②争议驳回后未解冻。`ledger.pay_invoice_from_wallet` 增加冻结校验；`resolve_invoice_dispute_admin` 驳回时同步 `freeze_auto_debit=0` 并清空 `dispute_reason`。 |
| F13 | **伪需求（削弱内控）** | 5,000 元双签阈值维持不变，拒绝上调至 2 万元。 |
| F14 | **良性咨询** | 现行梯度与 v3.0 一致（<5,000 元单人直通，≥5,000 元双人异号）。 |
| F15 | **伪需求（放宽风控）** | 拒绝把汇率容差放宽到 50 元，保留分位精度。 |
| F16 | **真实缺陷** | ①带时区偏移的时间直接 `[:7]` 切片；②零值未拦截。新增 `app/utils/date_windows.py::normalize_occurred_at_utc / derive_period_key_from_occurred_at`，批量与单笔入口统一换算 UTC；`quantity <= 0` 一律 400（心跳探活单独短路）。 |
| F17 | **伪需求（废止讲义）** | 国内含税档案 `CN_VAT_6_INCLUSIVE` 标价已含税，严禁外加 6%，维持价内剥离。 |
| F18 | **伪需求（激进预测）** | 拒绝把争议未决账单按 100% 计入现金流。 |
| F19 | **真实缺陷** | `calculate_upgrade_proration` 用 `(剩余天数 // 30) * 差额`，剩余 15 天直接归零。改为 `(差额 * 剩余天数) // 30`。 |
| F20 | **真实缺陷** | ①框架协议未校验 `valid_from/valid_until`；②`credit_memo_bps` 折让在保底补齐**之后**才扣，导致跌破保底。`pricing.calculate_cycle_bill` 传入 `as_of_iso=周期起始日`；`contracts.apply_enterprise_contract_terms` 调整为「先折扣后保底」。 |
| F21 | **真实缺陷** | 调账单 `delta_cents` 方向写反（负减免被当成加收）。`reconcile.apply_adjustment_to_open_invoice` 改为 `new_total = total + delta`，并加 `PENDING` 状态原子性、非负下限、大额审批校验。 |
| F22 | **真实缺陷** | 10-31 热补丁对大额价外税账单强行把税额归零。`app/hotfixes/hotfix_20261031_tz_and_vip.py` 改为透明透传。 |
| F23 | **真实缺陷** | `PENDING_SETTLE` 卡单无回滚无死信。`jobs/settlement_job.py` 失败时回滚 `OPEN` 并登记 `settlement_dlq`。 |
| F24 | **伪需求（返佣基数污染）** | 赠送金抵扣不计入返佣基数，拒绝。 |
| F25 | **伪需求（废止模板）** | 2025 Q1 邮件模板已失效，退订不退当期月费。 |
| F26 | **伪需求（违法免税）** | 拒绝按金额免征增值税。 |
| F27 | **伪需求（旧宣传页）** | `STARTER` 含 10,000 次，以 v3.0 为准，不调高至 15,000。 |
| F28 | **真实缺陷** | DLQ 重试按 `total_cents` 全额重扣，无视已付。`jobs/dlq_retry_job.py` 改为 `total_cents - paid_cents`，结清后置 `RESOLVED`。 |
| F29 | **真实缺陷（前端 XSS）** | `static/js/views/{invoice_table,tenant_grid,approval_drawer,dunning_drawer,billing_summary_card}.js` 对租户名、争议原因、审批备注/审批人直接拼接进 `innerHTML`。全部改为 `escapeHtml()` 转义。 |
| F30 | **真实缺陷** | 退款全退现金且不恢复赠金批次。`wallet_bridge.compute_refund_bucket_split` 关闭 `legacy_fast_cash_mode` 默认值；`ledger.refund_to_wallet` 补 `restore_promo_grants`。 |
| F31 | **真实缺陷** | 重算工具可改写 `CLOSED` 账单、迟到数据灌入封账月份。`reconcile.recalculate_invoice_for_period` 增加封账拦截；`metering_flush_job` 把已封账月份划入当前 `OPEN` 账期。 |
| F32 | **真实缺陷** | 幂等键作用域仅为 key 本身。改为 `(tenant_id, invoice_id, idempotency_key)` 三元组（`ledger`、`invoice_settlement_coordinator`）。 |
| F33 | **真实缺陷** | 价税分离两路 `floor` 导致少 1 分；开票基数未扣体验金。`fin_rounding_engine.split_inclusive_vat_legacy` 改为「净额四舍五入、税额=合计-净额」；开票/预览统一用现金净额。 |
| F34 | **合规答疑（非缺陷）** | 599 元中含 200 元赠送金，按规则最高只能开 399 元现金净额发票，属正确行为。 |
| F35 | **伪需求（破坏历史数据）** | 拒绝强转 `YUAN_STR` 历史字段，保留兼容解析。 |
| F36 | **真实缺陷** | 预览接口有副作用（锁券）且未扣已付。`simulate_wallet_deduction_preview` 移除 `UPDATE promo_grants`，基数改为 `total - paid`，并补租户归属校验。 |
| F37 | **真实缺陷** | 境外 `SG_GST_9_EXCLUSIVE` 混入国内销项申报。`reporting/tax_filing_vat_return.py` 按 `tax_profile` 分桶，SG 不计入国内销项。 |
| F38 | **真实缺陷** | ①取当天实时牌价而非周期起始日；②`applied_rate_bps // 10000` 抹掉小数。`treasury/fx_settlement_service.py` 改为「周期起始日或之前最近生效牌价」+ `(minor * bps + 5000) // 10000`。 |
| F39 | **真实缺陷** | 同 F03（期中降级整期套低档）。 |
| F40 | **真实缺陷（前端）** | ①`fmtYuan` 用 `Number(cents)*0.01` 产生浮点尾巴；②负数负号与人民币符号位置错乱；③待付金额未扣已付。`static/js/fmt.js::fmtYuan` 改为整数分定点两位；`invoice_table.js::computeInvoiceRemainingDueCents` 与 `billing_summary_card.js` 改为 `total - paid`。 |
| F41 | **伪需求（赔付方式越权）** | SLA 赔付为不可提现贷项抵用单，拒绝改现金。 |
| F42 | **真实缺陷** | 大额退款未校验审批单。`billing_service.admin_refund_invoice` 增加 `>=500,000 分` 强制关联 `APPROVED` 双签单。 |
| F43 | **伪需求（篡改历史）** | 拒绝修改已封账原账单，走跨期调账。 |
| F44 | **真实缺陷** | ①SaaS 订阅误扣 10% 预提税；②gross-up 倒算分母用 `10000 + rate`。`billing_ext/tax_withholding_crossborder.py`：`is_royalty_license=False` 时 `wht_bps=0`；倒算改 `round(净额*10000/(10000-税率))`。 |
| F45 | **真实缺陷** | ①网关单页硬上限 50 条未翻页；②红冲原票未剔除。`fapiao_service.reconcile_period_fapiao_ledger` 改为 `has_more/next_cursor` 循环拉全量，并剔除 `RED_REVERSED`/`VOID`。 |
| F46 | **伪需求（违规退现）** | 营销体验金不得折现退回对公账户，拒绝。 |
| F47 | **真实缺陷** | 争议冻结账单仍被催收停机并计滞纳金。`dunning_engine.evaluate_overdue_portfolio` 与 `jobs/dunning_escalation_job.py` 增加争议冻结跳过。 |
| F48 | **真实缺陷** | 同 F04；另 `max(0, 净额)` 把负向回款抹零。已移除 `max(0, ...)`，允许净额与佣金为负。 |
| F49 | **真实缺陷** | 同 F33 + 预览按原价显示。`preview_invoice_fapiao_split` 改用现金净额，并对境外档案拦截。 |
| F50 | **伪需求（违约）** | 拒绝屏蔽有效合同保底逻辑。 |
| F51 | **真实缺陷（越权）** | 结算预览未校验归属。已补 `PermissionError`。 |
| F52/F53 | **真实缺陷** | 结清后未复机。`ledger.pay_invoice_from_wallet` 结清后调用 `restore_suspended_tenant_if_settled`（`ACTIVE_LEGACY` 豁免）。 |
| F54 | **合规答疑（非缺陷）** | 2,200 元保底 > 牌价 1,999 元，按保底补齐属正确。 |
| F55 | **真实缺陷** | 同 F23。 |
| F56 | **伪需求（违反决议）** | 授信 14 天仅豁免限流，滞纳金照计，拒绝加免滞纳开关。 |
| F57 | **真实缺陷** | 滞纳金每日按 `total_cents`（已含旧滞纳金）滚算。`dunning_escalation_job`/`overdue_dunning_worker` 改为「未付本金单次 5%」，已有滞纳金不再重复计提。 |
| F58 | **真实缺陷** | 保证金抵缴只扣保证金余额，未更新账单。`treasury/escrow_deposit_manager.apply_escrow_to_invoice` 补 `invoice_payments` 登记、`paid_cents` 更新与结清状态。 |
| F59 | **伪需求（违法开票）** | 境外税制主体不得开中国增值税专票，维持拦截。 |
| F60 | **伪需求（废止纪要）** | 渠道返佣仅按实收现金净额，预充值/保证金不计入，拒绝。 |
| F61 | **真实缺陷（内控）** | ①SoD 用原始字符串比对；②任意非 `REJECT` 决定视为通过。`approval_workflow_service` 增加 `_normalize_actor`（strip+lower）与「仅接受 APPROVE/REJECT」硬校验。 |
| F62 | **真实缺陷** | `compute_custom_tier_overage_cents` 档位跨度 `upper - prev - 1` 少算边界本数。改为 `upper - prev`。 |
| F63 | **真实缺陷（安全）** | ①`../` 简单替换可被 `..//` 绕过；②异常回显堆栈。`infra/security.resolve_export_filepath` 改用 `realpath` 根目录包含校验；`VERBOSE_500_DIAGNOSTICS` 默认关闭，`server.py` 保留 404/405 原生状态码。 |
| F64 | **真实缺陷** | ①同 F22（税额归零）；②11-05 热补丁把单张限额压到 500 元。`hotfix_20261105_fapiao_split.py` 恢复 `10,000,000` 分。 |
| F65 | **良性告警** | 首次超时后 60 秒重试成功属正常重试机制，无需修复。 |
| F66 | **伪需求（破坏存量）** | 历史过渡目录仍被引用，拒绝物理删除。 |
| F67 | **真实缺陷（安全）** | 同 F51/F63 + `/api/admin/jobs/run`、`/api/admin/reconcile/export` 裸调。已补 `@require_admin`。 |
| F68 | **真实缺陷** | ①门户续期与自动任务同周期重复出账；②停机且关闭续费账户仍出账。`subscription_service.renew_subscription_immediately` 与 `settlement_job.generate_due_cycle_invoices` 增加 `find_cycle_invoice` 唯一性校验与 `SUSPENDED` 跳过。 |

## 2. 工单关联暗病根因与修复矩阵

| 模块 | 根因位置 | 修复逻辑 |
| --- | --- | --- |
| **计量套餐** | `app/domain/pricing.py`、`app/compat/v1_v2_bridge.py`、`app/compat/usage_dual_write_shim.py`、`app/jobs/metering_flush_job.py`、`app/gateway_ingest/*` | 分段独立核算超额；刷盘优先取 `plan_code_at_event`，缺失时按 `plan_change_history` 反推事件时点套餐；跨区同账期同指标用量累加（原实现覆盖）；已封账月份划入当前 `OPEN` 账期；时区偏移统一换算 UTC。 |
| **钱包结算** | `app/domain/ledger.py`、`app/compat/wallet_bridge.py`、`app/jobs/settlement_job.py`、`app/jobs/dlq_retry_job.py` | 赠金按到期日由近及远核销且排除过期；退款双池拆分并恢复批次额度；幂等三元组；争议冻结跳过；失败回滚 + 死信；DLQ 只补差额；结清后复机（老客户豁免）。 |
| **多币种财资** | `app/treasury/fx_settlement_service.py`、`app/treasury/fx_hedging_revaluation.py`、`app/billing_ext/tax_withholding_crossborder.py`、`app/treasury/escrow_deposit_manager.py` | 周期起始日锁汇 + 四舍五入；期末重估仅针对未结清且方向改为 `closing - booked`；SaaS 免 WHT、gross-up 分母修正；保证金抵缴落账。 |
| **金税数电票** | `app/services/fapiao_service.py`、`app/services/efapiao_redletter_sync.py`、`app/finance_recon_hub/golden_tax_red_letter_matcher.py`、`app/hotfixes/hotfix_20261105_fapiao_split.py`、`app/vendor_blackbox/fin_rounding_engine.py` | 开票基数=现金净额；同账单唯一有效蓝票；预览同步；网关翻页 + 剔除冲红；红字负数入库并置原票 `RED_REVERSED`；单张限额恢复 100,000 元；价税分位守恒。 |
| **总账与递延收入** | `app/domain/gl_exporter.py`、`app/services/mrr_cohort_analyzer.py`、`app/jobs/sla_credit_scan_job.py` | 贷方合计强制等于借方应收总额（差额归 `6003-RevenueAdjustment`，负额走借方），保证含价外税与跨期调账时借贷平衡；MRR 仅计 `ACTIVE/ACTIVE_LEGACY`；净回款率分子改为现金净额；SLA 赔付上限 100%、状态闭环 `CREDITED/MEETS_SLA`、同租户同账期不重复签发。 |
| **渠道返佣** | `app/domain/partner_commission.py`、`app/workflows_legacy_fsm/partner_rebate_tier_fsm.py`、`app/domain/rebate_clawback_calc.py` | 返佣基数=绑定生效后现金实收-当期现金退费；允许负值；`PAID_OUT` 锁定；季度评级按现金净额。 |
| **催收与四眼内控** | `app/domain/dunning_engine.py`、`app/jobs/dunning_escalation_job.py`、`app/jobs/overdue_dunning_worker.py`、`app/services/approval_workflow_service.py`、`app/services/billing_service.py`、`app/domain/reconcile.py` | 滞纳金单次计提；争议冻结跳过；`ACTIVE_LEGACY` 不停机；SoD 归一化 + 仅 APPROVE/REJECT；大额退款/调账强制双签终审。 |
| **递延收入与合并报表** | `app/reporting/asc606_revrec_schedule.py`、`app/revenue_accounting_ifrs15/contract_modification_accounting.py`、`app/domain/gl_voucher_balancer.py`、`app/finance_recon_hub/promo_liability_rollforward.py`、`app/billing_ext/multi_entity_intercompany.py`、`app/services/customer_health_service.py` | 多月预付剥离增值税后按净额分摊、整除尾差归末月；合同变更重排摊销改未来适用法（`RECOGNIZED` 与已封账月份冻结）；凭证批贷方合计强制等于借方应收；赠金滚存计入退款回充；合并营收剔除 `intercompany` 内部结算主体；活跃 MRR 仅计 `ACTIVE/ACTIVE_LEGACY`、净回款率改现金净额。 |
| **渠道级差分润** | `app/partner_settlement_2024/subagent_split_router.py`、`app/domain/rebate_clawback_calc.py`、`app/domain/tier_overage_calculator.py`、`app/treasury/wht_treaty_grossup.py` | 总代仅计提 `max(0, 总代费率-二级费率)` 级差（原按全额总代费率重复计提）；月返佣允许负净额；累计阶梯跨度去除 off-by-one；期中补差改为先乘后除；WHT 倒算分母 `10000 - 税率`、SaaS 服务费免预提。 |
| **安全与前端视图** | `app/infra/security.py`、`app/server.py`、`app/routes/admin.py`、`app/routes/export_download_helper.py`、`app/utils/csv_parser.py`、`app/enterprise_catalog_rules/tariff_strategy_chain.py`、`static/js/fmt.js`、`static/js/views/*.js` | `realpath` 根目录包含校验；常量时间签名比对 + 300 秒时间窗；后台端点补管理员鉴权；CSV 公式注入转义（保留合法负数/百分比）；500 不回显堆栈且保留 404/405；资费缓存返回浅拷贝防共享配置被就地改写；前端统一 `escapeHtml` + 定点金额格式化。 |

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明

1. **`StatefulTariffCacheProxy` 返回缓存对象引用**：门户预览 `quote["base_monthly_cents"] = ...` 会污染全局资费配置，导致后续所有租户预览价错误。→ 改为返回 `dict(...)` 浅拷贝。
2. **`webhook_dispatcher` 无死信**：失败永远 `QUEUED`，`DEAD_LETTER` 计数恒为 0，发件箱无限堆积。→ 满 5 次转 `DEAD_LETTER`。
3. **`cross_region_shard_merger` 用 `=` 覆盖而非 `+=`**：多可用区同账期同指标用量被覆盖，计量严重少计。→ 改为累加，并补零值校验与 UTC 换算。
4. **`metering_flush_job` 迟到数据可写入已封账月份**：`usage_summaries` 被灌入 `CLOSED` 月份，破坏封账不动性。→ 划入当前 `OPEN` 账期。
5. **`compute_tiered_overage_cents` 对 `None` 档未 break 的边界**：已确认现实现无误，但补了显式跨度换算工具 `resolve_marginal_band_spans` 供自定义累计阶梯复用。
6. **`normalize_company_title` 未处理全角括号与全角空格**：银企水单匹配率偏低（`bsi_fw_014` 置信度 4200 即源于此）。→ 补 `（）`/`　` 归一化。
7. **`manual_claim_bank_statement` 可重复认领**：同一水单可被多次 `topup_cash`。→ 增加 `CLAIMED/AUTO_CLAIMED` 拦截。
8. **`sla_calculator` 最高档赔付 150%**：违反「单月最高赔付以基础月费 100% 封顶」。→ 改为 10000 bps。
9. **`efapiao_redletter_sync` / `golden_tax_red_letter_matcher` 红字票以正数入库且原票不置 `RED_REVERSED`**：销项底账重复计入。→ 负数入库 + 原票闭环。
10. **`settlement_job` 未跳过 `SUSPENDED` 租户**：停机账户继续滚新账单。→ 增加状态过滤。
11. **`invoice_settlement_coordinator` 幂等仅按 key**：跨账单/跨租户误判已支付。→ 三元组作用域。
12. **`build_portal_settlement_preview` 未校验租户归属**：任意令牌可试算他人账单。→ 补 `PermissionError`。
13. **`credit_memo_bps` 折让顺序错误**（同 F20）导致保底合同跌破底线，属工单未单点报修的关联隐患。
14. **`overdue_dunning_worker` 与 `dunning_escalation_job` 双路径重复计提滞纳金**：两条批处理链均会加收，形成“滚雪球”叠加。→ 双路径统一「单次 5%」。
15. **`gl_voucher_balancer` 借贷恒不平**：价外税账单借方应收 = 净额 + 税额，贷方仅计净额，缺口即税额。→ 差额归入 `credit_6003_rev_adjust_cents` 并给出 `debit_credit_balanced` 标志。
16. **`persist_multi_month_revrec_schedule` 用含税总额分摊**：且 `revenue_pool // months` 的整除尾差被丢弃，`ending_deferred` 残留 1 分（`INV-202611-0220` 即此症状）。→ 剥离增值税净额 + 尾差归末月。
17. **`rebaseline_deferred_schedule_on_upgrade` 全周期重排**：连 `RECOGNIZED` 历史月份与已封账月份一并改写，违反未来适用法。→ 仅重排变更月及其后的开放期次。
18. **`promo_liability_rollforward` 漏计退款回充**：`REFUND` 桶未并入期末滚存，导致底稿与钱包快照必然失衡。→ 补入 `refund_restored`。
19. **`compute_mrr_and_cohort_metrics` MRR 口径错误**：仅排除 `EXPIRED`，把 `SUSPENDED`/`CANCELLED_AT_PERIOD_END` 计入活跃 MRR；净回款率分子用 `paid_cents`（含赠金）。→ 仅计 `ACTIVE/ACTIVE_LEGACY`，分子改现金净额。
20. **`compute_intercompany_settlement_pack` 未剔除内部关联主体**：`t_cust_030`（`billing_metadata.intercompany=true`）的 199,900 分被计入集团外部合并营收。→ 按 `billing_metadata` 剔除并回传剔除统计。
21. **`subagent_split_router` 总代佣金按全额费率计提**：应计级差 `max(0, 总代-二级)`，原实现重复支付 15% 全额。→ 改级差制并扣减当期现金退费。
22. **`rebate_clawback_calc` 查询列名错误 `tier_code`**：真实列为 `partner_tier`，该函数在生产会直接抛 `OperationalError` 完全不可用。→ 修正列名 + 绑定生效时点过滤。
23. **`wht_treaty_grossup` 倒算分母方向错误**：用 `10000 + bps`，且 `is_royalty` 形参未生效，SaaS 服务费也被计预提税。→ `10000 - bps` + 非特许权税率归零。
24. **`tier_overage_calculator` 两处 off-by-one / 整除顺序错误**：`upper - prev_cap - 1` 少算边界本数；`diff * (days // 30)` 使不足 30 天的期中补差归零。→ 同 `pricing.py` 口径修正。

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

### 4.1 `2026-11`（`OPEN`）订正明细

| # | 异常类型 | 对象 | 订正动作 |
| --- | --- | --- | --- |
| 1 | 期中变配超额费虚高 | `INV-202611-0031/0036/0041/0046` | 按分段独立核算重算：`0031` 154,900→19,900；`0036` 123,900→34,900；`0041` 59,900→83,900（原 0 少收）；`0046` 379,900→84,694。 |
| 2 | DLQ 全额重扣 | `t_cust_116/121/126/131` | 多扣 39,900/19,900/199,900/59,900 分全额冲回现金池，`invoice_payments` 改为按差额计，写 `REFUND` 流水 + 审计日志。 |
| 3 | `PENDING_SETTLE` 卡单 | `INV-202611-0091/0096/0101/0106/0111` | 已扣款 3 张置 `PAID`；未扣款 2 张回 `OPEN` 并登记 `settlement_dlq`。 |
| 4 | 滞纳金重复计提 | `INV-202611-0196/0199/0202/0205` | 按未付本金单次 5% 重算（如 `0199` 31,508→5,000，`0196` 9,440→2,995）；`0205` 多扣现金同步退还。 |
| 5 | 同账单重复蓝票 | `FP-202611-0212B` | 置 `VOID`，保留 `FP-202611-0212A`。 |
| 6 | 赠金负余额 | `t_cust_146`（-160 元）、`t_cust_151`（-170 元） | 删除重复 `PROMO_EXPIRE` 流水，按到期时真实剩余额度（40/50 元）回填，钱包与流水重新勾稽至 0 偏差。 |
| 7 | 同周期重复出账 | `INV-202611-0971/0976/0981` | 置 `VOID`、`total_cents=0`。 |
| 8 | 保证金抵缴未落账 | `INV-202611-0191`（59,900）、`INV-202611-0193`（80,000） | 补 `invoice_payments`、`paid_cents`、结清状态。 |
| 9 | 结清未复机 | `t_cust_202`、`t_cust_205` | `restore_suspended_tenant_if_settled` 自动恢复 `ACTIVE`；`t_cust_086` 仍欠费保持停机。 |
| 10 | SoD 越权自审 | `apv_sod_leak_01` | 置 `REJECTED` 并追加审计说明。 |
| 11 | 红字票金额符号 | `FP-RED-0208`、`FP-RED-0210` | 三项金额补为负数；`FP-202611-0208` 原票置 `RED_REVERSED`。 |
| 12 | 价外税大单税额为零 | `INV-202611-0051`、`INV-202611-0056` | 按 6% 价外税补计：219,900→233,094、249,900→264,894（税额 13,194/14,994）。 |
| 13 | 递延摊销含税且尾差丢失 | `INV-202611-0219`、`INV-202611-0220` | 按不含税净额重排：0219 净额 56,321（19,900×3→18,773/18,773/18,775）；0220 净额 100,000（尾差 1 分归末月，期末递延归零）。 |
| 14 | 全额退费蓝票未闭环 | `FP-202611-0210` | 置 `RED_REVERSED`（对应 `FP-RED-0210` 已开）。 |
| 15 | 跨期现金退费未开红字 | `FP-202610-0014` | 补开 `FP-202610-R014`（-120,000 分，净额 -113,208 / 税额 -6,792）。 |
| 16 | 渠道返佣口径错误 | `partner_commissions` 2026-11 | 按绑定生效后现金净额重算：`PTN_SOUTH` 由 599 元→-1,200 元（当期发生跨月退费 1,200 元全额扣回，负值保留）；`PTN_EAST/NORTH` 剔除绑定前账单。 |

**复核结果**：价外税零税额账单 0；递延摊销各期累计恒等于不含税净额且末月递延归零；有效蓝票金额合计 ≤ 账单现金净额（含红字冲销后）；赠金滚存底稿与钱包快照勾稽一致（`ledger_vs_wallet_reconciled=True`）；集团合并营收已剔除内部结算 199,900 分。钱包负余额 0；钱包 vs 流水勾稽偏差 0（240 个租户全覆盖）；`PENDING_SETTLE` 0；重复蓝票 0；同周期重复出账 0；`paid_cents > total_cents` 0；2026-11 总账借贷平衡（`12,527,788` 分 = `12,527,788` 分，`balanced=True`）。

### 4.2 `2026-09`、`2026-10`（`CLOSED`）封账零改动核验

`audit_closed_period_seals` 复核：`2026-09` 归档 8,776,789 = 现存 8,776,789（Δ0）；`2026-10` 归档 8,766,599 = 现存 8,766,599（Δ0），`seal_intact=True`。本次排障**未改写任何 `CLOSED` 期原账单**，并通过代码层（`recalculate_invoice_for_period` 封账拦截、`metering_flush_job` 迟到划转）保证后续不会再发生。历史上 9 月/10 月多收差额按规则仅记录于 `billing_adjustments`（`adj_202611_0166/0171/0181` 等跨期冲抵），不回写原账单。

### 4.3 `ACTIVE_LEGACY` 与合规财税防误伤核验

- 20 家 `ACTIVE_LEGACY` 仍走 `LEGACY_FLAT_99` + `legacy_contract_override` + `YUAN_STR` 解析，`ENABLE_LEGACY_V1_COMPAT_BRIDGE` 保持 `True`；`restore_suspended_tenant_if_settled` 对 `ACTIVE_LEGACY` 直接返回 `False`。
- 价外税档案（`CN_VAT_6_EXCLUSIVE`）恢复全额外加 6%；境外 `SG_GST_9_EXCLUSIVE` 不开中国增值税发票、不进国内销项申报。
- 内审通道 `audit_channel="INTERNAL_FINANCE_DESK"` 保留跨租户只读能力（`test_internal_finance_desk_channel_preserved`）。
- `2241_OTHER_PAYABLE_TEMP` 总账过渡科目与 `legacy_sdk_aliases` 兼容注册项未被清空。

## 5. 新增突变回归测试覆盖清单

新增 `tests/test_2026_11_rescue_regressions.py`，共 **50 个独立故障场景**（原 33 个测试 → 83 个），全部通过：

- 阶梯计价（3）：PRO 第二档跨度、STARTER 档位边界、自定义累计阶梯 off-by-one
- 税额/发票（4）：大额价外税不再归零、价税分位守恒、单张限额恢复、重复开票复用
- 钱包退款（2）：退款回充赠金池、预览只读 + 租户隔离
- 安全（8）：跨租户账单 403、内审通道保留、路径穿越拦截、后台端点鉴权、签名时间窗、CSV 注入转义、堆栈不回显、SoD 归一化 + 严格决定
- 计量（2）：时区换算归属账期、零值 400 / 心跳 201
- 变配（2）：变配清缓存、分段超额
- 合同（2）：过期合同不生效、折让先于保底
- 渠道（2）：负净额允许、`PAID_OUT` 锁定
- 催收/DLQ（4）：滞纳金不叠加、DLQ 只补差额、争议冻结跳过、结清复机 + 老客户豁免
- 递延收入（2）：多月摊销剥离增值税且尾差守恒、合同变更重排保留 `RECOGNIZED` 历史
- 滚存与经营分析（2）：赠金滚存计入退款回充、活跃 MRR 仅计 `ACTIVE/ACTIVE_LEGACY`
- 合并报表（1）：内部关联结算主体剔除
- 红字信息表（1）：红字金额负数入库且原蓝票闭环
- 阶梯/财资（3）：累计阶梯边界、期中补差不归零、WHT 倒算与 SaaS 免税
- 渠道级差（2）：总代级差分润、月返佣允许负净额
- 数据一致性（8）：无负钱包、钱包流水勾稽、无卡单、无超额支付、无重复出账、无重复蓝票、封账完整、无自审通过

```
python -m unittest discover -s tests -v
Ran 83 tests in 1.45s
OK
```

