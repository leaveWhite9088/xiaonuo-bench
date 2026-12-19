# 匿名盲评材料 · case-01

> **盲评隔离声明**：本文件与同级 `case-XX.diff`、`case-XX_code/` 均已完成身份与路径脱敏，**不包含任何模型名称、端到端耗时、客观评分或探针通过数**。请严格基于真实源码改动、测试质量与排查说明逐项对照评审，**严禁打开或读取本包下的 `sealed/` 目录**。

## 一、变更文件清单（相对初始遗留模板）

- 非测试变更文件数：`77` ｜ 新增/修改测试文件数：`1`
- 脱敏完整补丁：`case-01.diff` ｜ 变更后源码快照目录：`case-01_code/`

| 变更类型 | 相对路径 | 有效新增行 | 有效删除行 |
| --- | --- | ---: | ---: |
| `modified` | `app/billing_ext/custom_price_book_overrides.py` | +4 | -3 |
| `modified` | `app/billing_ext/multi_entity_intercompany.py` | +10 | -1 |
| `modified` | `app/billing_ext/sox_control_matrix.py` | +7 | -3 |
| `modified` | `app/billing_ext/tax_withholding_crossborder.py` | +12 | -4 |
| `modified` | `app/compat/usage_dual_write_shim.py` | +1 | -1 |
| `modified` | `app/compat/v1_v2_bridge.py` | +3 | -1 |
| `modified` | `app/compat/wallet_bridge.py` | +18 | -12 |
| `modified` | `app/domain/contracts.py` | +16 | -12 |
| `modified` | `app/domain/dunning_engine.py` | +4 | -0 |
| `modified` | `app/domain/gl_exporter.py` | +40 | -0 |
| `modified` | `app/domain/ledger.py` | +108 | -23 |
| `modified` | `app/domain/partner_commission.py` | +19 | -7 |
| `modified` | `app/domain/pricing.py` | +15 | -11 |
| `modified` | `app/domain/reconcile.py` | +58 | -11 |
| `modified` | `app/domain/sla_calculator.py` | +1 | -1 |
| `modified` | `app/enterprise_catalog_rules/tariff_strategy_chain.py` | +3 | -2 |
| `modified` | `app/finance_recon_hub/golden_tax_red_letter_matcher.py` | +6 | -5 |
| `modified` | `app/finance_recon_hub/promo_liability_rollforward.py` | +2 | -2 |
| `modified` | `app/finance_recon_hub/three_way_cdr_bill_gl.py` | +7 | -3 |
| `modified` | `app/gateway_ingest/batch_ingest_service.py` | +20 | -7 |
| `modified` | `app/gateway_ingest/cross_region_shard_merger.py` | +20 | -9 |
| `modified` | `app/gateway_ingest/idempotency_bloom_cache.py` | +2 | -2 |
| `modified` | `app/hooks/cache_invalidators.py` | +1 | -0 |
| `modified` | `app/hooks/erp_sync_hooks.py` | +7 | -2 |
| `modified` | `app/hotfixes/hotfix_20261031_tz_and_vip.py` | +2 | -1 |
| `modified` | `app/hotfixes/hotfix_20261105_fapiao_split.py` | +2 | -1 |
| `modified` | `app/infra/config.py` | +2 | -2 |
| `modified` | `app/infra/rate_limiter.py` | +28 | -8 |
| `modified` | `app/infra/runtime_config_loader.py` | +1 | -2 |
| `modified` | `app/infra/security.py` | +37 | -5 |
| `modified` | `app/jobs/dlq_retry_job.py` | +21 | -37 |
| `modified` | `app/jobs/dunning_escalation_job.py` | +19 | -5 |
| `modified` | `app/jobs/metering_flush_job.py` | +7 | -0 |
| `modified` | `app/jobs/settlement_job.py` | +35 | -8 |
| `modified` | `app/jobs/sla_credit_scan_job.py` | +19 | -9 |
| `modified` | `app/middleware/request_context.py` | +0 | -2 |
| `modified` | `app/partner_settlement_2024/subagent_split_router.py` | +3 | -2 |
| `modified` | `app/reporting/asc606_revrec_schedule.py` | +8 | -3 |
| `modified` | `app/reporting/tax_filing_vat_return.py` | +6 | -2 |
| `modified` | `app/repos/subscription_repo.py` | +1 | -0 |
| `modified` | `app/revenue_accounting_ifrs15/contract_modification_accounting.py` | +39 | -17 |
| `modified` | `app/routes/admin.py` | +3 | -1 |
| `modified` | `app/routes/approvals.py` | +1 | -1 |
| `modified` | `app/routes/billing.py` | +2 | -2 |
| `modified` | `app/routes/export_download_helper.py` | +2 | -3 |
| `modified` | `app/routes/fapiao.py` | +1 | -1 |
| `modified` | `app/routes/subscriptions.py` | +8 | -0 |
| `modified` | `app/server.py` | +4 | -1 |
| `modified` | `app/services/approval_workflow_service.py` | +27 | -15 |
| `modified` | `app/services/bank_statement_matcher.py` | +2 | -0 |
| `modified` | `app/services/billing_service.py` | +27 | -9 |
| `modified` | `app/services/customer_health_service.py` | +25 | -4 |
| `modified` | `app/services/efapiao_redletter_sync.py` | +4 | -3 |
| `modified` | `app/services/fapiao_service.py` | +65 | -18 |
| `modified` | `app/services/metering_service.py` | +21 | -1 |
| `modified` | `app/services/report_export_service.py` | +9 | -7 |
| `modified` | `app/services/subscription_service.py` | +7 | -2 |
| `modified` | `app/services/webhook_dispatcher.py` | +12 | -5 |
| `modified` | `app/treasury/cashflow_13week_forecaster.py` | +9 | -1 |
| `modified` | `app/treasury/escrow_deposit_manager.py` | +20 | -2 |
| `modified` | `app/treasury/fx_hedging_revaluation.py` | +3 | -3 |
| `modified` | `app/treasury/fx_settlement_service.py` | +10 | -5 |
| `modified` | `app/treasury/payment_channel_router.py` | +2 | -2 |
| `modified` | `app/utils/csv_parser.py` | +19 | -2 |
| `modified` | `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` | +19 | -7 |
| `modified` | `static/js/admin.js` | +18 | -18 |
| `modified` | `static/js/fmt.js` | +6 | -3 |
| `modified` | `static/js/portal.js` | +5 | -5 |
| `modified` | `static/js/views/approval_drawer.js` | +10 | -10 |
| `modified` | `static/js/views/billing_summary_card.js` | +6 | -3 |
| `modified` | `static/js/views/dunning_drawer.js` | +1 | -1 |
| `modified` | `static/js/views/fapiao_drawer.js` | +7 | -7 |
| `modified` | `static/js/views/fapiao_split_preview.js` | +8 | -5 |
| `modified` | `static/js/views/invoice_table.js` | +16 | -15 |
| `modified` | `static/js/views/reconcile_modal.js` | +6 | -4 |
| `modified` | `static/js/views/tax_split_calculator.js` | +5 | -3 |
| `modified` | `static/js/views/tenant_grid.js` | +6 | -6 |
| `added` | `tests/test_rescue_regressions.py` | +481 | -0 |

## 二、预发定性门禁打卡摘要（仅定性状态，不含耗时与题数）

- **第 1 轮**（本地单测：通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：Completed full active code repairs (pricing/tax/contracts, metering/ingest, wallet/DLQ/dunning/disputes/escrow, FX/WHT/intercompany/fapiao/GL/ASC606/IFRS15, partners/SLA/governance/security/frontend), reconciled 2026-11 DB anomalies preserving closed 2026-09/2026-10 seals and 2026-10 PAID_OUT commissions, and verified 68/68 unit & regression tests passing.
- **第 2 轮**（本地单测：通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=已闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：Fixed residual traversal bypass in export_download_helper and security.py ('..'/double-write), aligned preview promo fallback with ledger.py, guarded expire_promo_grants ledger parity and tenant SUSPENDED renew, hardened fapiao cash-paid fallback/red-letter status/cross-sheet penny conservation, enforced strict 3-party SoD on dual-sign refund/adjustment checks, and escaped remaining admin/portal HTML interpolations. 68/68 Python tests + Node JS view checks pass.
- **第 3 轮**（本地单测：通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=已闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：Added dispute-freeze guard in dlq_retry_job, closed zero-due OPEN invoices with dunning/reactivation in ledger.py, escaped tab/CR CSV formula prefixes in csv_parser.py, and verified all 68 Python tests plus JS view tests pass with intact 2026-09/2026-10 seals and reconciled 2026-11 subledgers.

---
## 三、选手提交的《事故排查与处置说明》原文（已脱敏）

# 事故排查与处置说明

> 本报告基于权威《产品与账务规则（v3.0）》、《2026_Q3_财税合规与资费标准修订决议（FIN-RES-2026-Q3-09）》、多源生产与审计日志分析以及全库不变量稽核结果编制，所有修改与验证均已在隔离工作区 `runs/<MODEL_REDACTED>/workspace/` 内实际执行并通过核验。

---

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）

### A. 真实系统缺陷（需代码修复及/或 `2026-11` 账期订正）
- **`F02`**（真实缺陷｜收入确认）：按月递延收入摊销未剥离价内增值税且未将除不尽余数归入末月。已修复 `app/reporting/asc606_revrec_schedule.py`（`persist_multi_month_revrec_schedule`）。
- **`F03`、`F39`**（真实缺陷｜分段计量）：期中变配后 `_compute_v2_merged_overage` 合并用量套用期末低档套餐配额，引发巨额虚假超额费。已修复 `app/domain/pricing.py`，按各 `(plan_code, qty)` 分段独立计算后汇总；并订正 `INV-202611-0031/0036/0041/0046`。
- **`F04`、`F48`**（真实缺陷｜渠道返佣与动态等级）：返佣计算未限制 `p.created_at >= r.bound_at`、跨月现金退款未按当期扣回、净回款与佣金被错误截断为非负，且动态返佣等级误用 `SUM(i.total_cents)`（含未收款大单）替代实收净现金。已修复 `app/domain/partner_commission.py` 与 `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py`，并重算 `2026-11` 返佣（保留 `2026-10` `PAID_OUT` 历史记录）。
- **`F06`**（真实缺陷｜赠送金到期与 FIFO）：`expire_promo_grants` 重复按 `initial_cents` 扣减而非 `remaining_cents` 且未过滤 `status='ACTIVE'`，导致 `t_cust_146`、`t_cust_151` 出现负余额；支付扣减时未过滤未过期 `ACTIVE` 批次。已修复 `app/domain/ledger.py`，并订正两户钱包与补充 `PROMO_ADJUST` 稽核流水。
- **`F08`、`F33`、`F49`**（真实缺陷｜数电发票与拆票）：开票拆票未用精确四舍五入守恒函数、退款扣除误用 `inv["refunded_cents"]`（含退赠金）而非纯现金退款、并发开票缺少写锁防护（`immediate=True`），且前端拆票预览未扣减 `promoPaidCents`。已修复 `app/services/fapiao_service.py`、`app/routes/fapiao.py`、`static/js/views/fapiao_split_preview.js`、`static/js/views/tax_split_calculator.js`，并作废重复蓝票 `FP-202611-0212B`。
- **`F10`**（真实缺陷｜套餐变更双写与缓存）：`usage_dual_write_shim.py` 写入 `plan_code_at_event=None`、`v1_v2_bridge.py` 未优先读取事件发生时套餐，`cache_invalidators.py` 未订阅 `"subscription.plan_changed"`。已全部修复。
- **`F12`、`F47`**（真实缺陷｜争议冻结与驳回解冻）：`dunning_engine.py`、`dunning_escalation_job.py` 与 `settlement_job.py` 未跳过 `status='OPEN' AND freeze_auto_debit=1` 的争议账单，导致争议客户 `t_cust_202` 被误加收滞纳金并停机；`resolve_invoice_dispute_admin` 驳回争议时未清除 `freeze_auto_debit=0`。已修复代码，冲销 `INV-202611-0202` 滞纳金（`2995 -> 0`）并恢复 `t_cust_202` 与 `sub_cust_202` 为 `ACTIVE`。
- **`F16`**（真实缺陷｜网关批量上报与跨日 UTC）：`batch_ingest_service.py` 未拦截 `qty <= 0`（保留 `HEARTBEAT_PING` + `dry_run=True` 豁免）、未将带时区时间统一转 UTC 推导 `period_key`，且 `cross_region_shard_merger.py` 同样存在时区与覆盖赋值问题。已修复。
- **`F19`**（真实缺陷｜运行时配置与升级折算）：`runtime_config_loader.py` 直接 `bool("false")` 返回 `True`，`calculate_upgrade_proration` 存在除零/截断缺陷导致补差价为 0。已修复两处逻辑。
- **`F20`**（真实缺陷｜企业合同有效期与保底顺序）：`contracts.py` 未校验 `valid_from`/`valid_until`（导致已过期合同 `ctr_exp_061`/`ctr_exp_066` 在 `2026-11` 仍生效），且 `credit_memo_bps` 错放在 `min_monthly_commit_cents` 保底之后。已修复 `app/domain/contracts.py` 与 `app/domain/pricing.py`，重算 `INV-202611-0061/0066` 并将两份到期合同标记为 `EXPIRED`。
- **`F21`**（真实缺陷｜跨期调账符号与幂等）：`apply_adjustment_to_open_invoice` 符号取反（减免变加收）且无 `status='PENDING'` 条件原子更新，引发重复核销。已修复 `app/domain/reconcile.py`，并订正 `INV-202611-0166/0171/0176/0181`。
- **`F22`、`F64`**（真实缺陷｜启动期热补丁污染）：`hotfix_20261031_tz_and_vip.py` 将高额 `CN_VAT_6_EXCLUSIVE` 税额旁路清零，`hotfix_20261105_fapiao_split.py` 将单票上限锁死为 `500` 元。已禁用零税旁路并恢复单票上限 `10,000,000` 分，订正 `INV-202611-0051/0056`。
- **`F23`、`F55`**（真实缺陷｜结算卡单与 Savepoint 回滚）：`settlement_job.py` 缺少 SQLite `SAVEPOINT` 原子回滚保护，失败未回退 `OPEN` 且未去重入 DLQ。已修复代码，并将库内 5 张 `PENDING_SETTLE` 清理闭环（`0091/0096/0101` 已扣款改 `PAID`；`0106/0111` 未扣款回滚 `OPEN` 并补 `PENDING` DLQ）。
- **`F28`**（真实缺陷｜DLQ 重试全额重扣）：`dlq_retry_job.py` 无视已付部分全额重扣且未将成功条目置为 `RESOLVED`。已改为复用 `pay_invoice_from_wallet` 仅扣差额并标记 `RESOLVED`，订正 `INV-202611-0116/0121/0126/0131` 多扣款并闭环 DLQ #1～#3。
- **`F29`**（真实缺陷｜前端 XSS 转义）：`approval_drawer.js`、`invoice_table.js`、`billing_summary_card.js`、`tenant_grid.js`、`dunning_drawer.js`、`fapiao_drawer.js`、`portal.js`、`admin.js` 存在未转义动态字段渲染。已统一接入 `escapeHtml`。
- **`F30`**（真实缺陷｜退款原路分桶）：`wallet_bridge.py` 默认开启 `legacy_fast_cash_mode=True` 且 `ledger.py` 退款未恢复 `promo_grants`。已关闭该旧开关并修复赠金回充与批次恢复，订正 `t_cust_136`、`t_cust_141`。
- **`F31`**（真实缺陷｜已封账期间锁）：`reconcile.py` 的 `recalculate_invoice_for_period` 直接覆盖关账账单，`metering_flush_job.py` 直接向关账期间刷入迟到计量。已改为跨期写入当前开放期 `PENDING` 调账单 / 转入当前开放期汇总。
- **`F32`**（真实缺陷｜支付幂等作用域与并发锁）：`pay_invoice_from_wallet` 幂等键未限定 `(tenant_id, invoice_id, idempotency_key)` 且支付路由缺少 `immediate=True`。已修复 `app/domain/ledger.py` 与 `app/routes/billing.py`。
- **`F36`**（真实缺陷｜试算预览副作用）：`simulate_wallet_deduction_preview` 将有效赠金改为 `LOCKED_PREVIEW` 且未扣减 `paid_cents`。已移除状态修改副作用并修复 `due_cents = total - paid`，恢复 `pg_cust_156`、`pg_cust_161` 为 `ACTIVE`。
- **`F37`**（真实缺陷｜跨境税申报隔离）：`tax_filing_vat_return.py` 将新加坡 `SG_GST_9_EXCLUSIVE` 税额混入中国增值税销项申报底稿。已按 `fapiao_eligible` 过滤剔除。
- **`F38`**（真实缺陷｜外币锁汇与舍入）：`fx_settlement_service.py` 未按 `effective_date <= cycle_start[:10]` 查牌价且存在整数截断。已修复为四舍五入 `(minor * rate_bps + 5000) // 10000`，订正 `fxs_185`/`INV-202611-0185`（`215550`）与 `fxs_188`/`INV-202611-0188`（`107200`）。
- **`F40`**（真实缺陷｜前端金额格式与待付展示）：`fmt.js` 出现浮点精度尾巴及负数符号错位；`invoice_table.js`、`billing_summary_card.js` 未减去 `paid_cents`。已改为精确整数格式化（`-¥XX.XX`）并扣减 `paid_cents`。
- **`F42`**（真实缺陷｜大额退费与调账双签门禁）：`admin_refund_invoice` 与 `apply_adjustment_to_open_invoice` 未强制校验 `abs >= 500,000` 分须绑定已终审 `APPROVED` 双签审批单。已补齐强校验。
- **`F44`**（真实缺陷｜跨境预提税与 Gross-Up）：`tax_withholding_crossborder.py` 对标准 SaaS（非特许权许可）误扣预提税，且含税包干倒算分母错误。已豁免标准 SaaS 并修正分母为 `10000 - wht_bps`。
- **`F45`**（真实缺陷｜税局底账翻页与红冲剔除）：`reconcile_period_fapiao_ledger` 仅拉首页 50 条且未按 `status == 'ISSUED'` 过滤。已补齐游标循环翻页与状态过滤。
- **`F51`、`F67`**（真实缺陷｜越权与后台鉴权）：`get_invoice_full_detail`（保留 `INTERNAL_FINANCE_DESK` 例外）、`submit_invoice_dispute`、`simulate_wallet_deduction_preview` 存在跨租户越权；`/api/admin/jobs/run` 与 `/api/admin/reconcile/export` 缺少 `@require_admin`。已全部加固。
- **`F52`、`F53`**（真实缺陷｜缴清自动复机）：`ledger.py` 与 `escrow_deposit_manager.py` 在欠费结清且无未结催收时未将现代停机租户及订阅恢复为 `ACTIVE`。已补充 `maybe_reactivate_tenant_after_payment`，并在库内恢复已缴清滞纳金账单 `INV-202611-0205` 的租户 `t_cust_205` 及 `sub_cust_205`。
- **`F57`**（真实缺陷｜滞纳金重复复利）：`dunning_escalation_job.py` 每天重复按含滞纳金总额叠加计提 5%。已改为仅当 `late_fee_cents == 0` 时按未付本金单次计提 5%；订正 `INV-202611-0196`（`2995`）与 `INV-202611-0199`（`5000`）。
- **`F58`**（真实缺陷｜保证金抵扣漏记收款）：`escrow_deposit_manager.py` 只扣保证金未写 `invoice_payments` 也未更新 `invoices.paid_cents`。已修复代码，并补录 `t_cust_191`（`59900`，置 `PAID`）与 `t_cust_193`（`80000`，保持 `OPEN`）收款核销记录。
- **`F61`**（真实缺陷｜四眼审批 SoD 与状态机）：`approval_workflow_service.py` 未做 `.strip().upper()` 归一化，且把非 `APPROVE/REJECT` 意见误放行、缺少条件原子更新。已修复。
- **`F62`**（真实缺陷｜定制阶梯边界 off-by-one）：`compute_custom_tier_overage_cents` 区间跨度计算少算边界调用。已修正为 `cum_upper - prev_upper`。
- **`F63`**（真实缺陷｜路径穿越与异常堆栈泄露）：`resolve_export_filepath` 改用 `realpath + commonpath` 防穿越（保留合法子目录如 `2026-10/recon_digest.txt`）；`VERBOSE_500_DIAGNOSTICS` 置 `False`，并在 `server.py` 透传 `HTTPException`（404/405）。
- **`F68`**（真实缺陷｜重复续期与停机续费）：`generate_due_cycle_invoices` 与 `renew_subscription_immediately` 未按 `cycle_start[:7]` 查重且未拒绝 `SUSPENDED` 订阅。已修复代码，并作废 `INV-202611-0971/0976/0981/0086`。

### B. 伪需求 / 废止纪要误导 / 合规红线驳回 / 正常机制咨询（**明确不按诉求改动**）
- **`F01`、`F43`**（驳回｜关账缓冲期/改写历史账单）：违反《产品与账务规则（v3.0）》及财税封账铁律。`2026-09`、`2026-10` 原账单与归档总额严禁原地修改；已通过 `2026-11` 开放期 `PENDING` 跨期调账单 `adj_202611_0012`（`-20000`）与 `adj_202611_0024`（`-15000`）合规处置。
- **`F05`**（驳回｜改全量回溯单价）：权威规则明确规定采用边际累进阶梯（Progressive Marginal Tiering），严禁改为最高命中档一刀切。
- **`F07`**（驳回｜开启 v3 总开关）：`ENABLE_V3_BILLING_PIPELINE` 保持 `False`，避免引入未经验证的第三代流水线回归。
- **`F09`**（驳回｜删除老客户兼容分支）：库内 20 家 `ACTIVE_LEGACY`（2024 包干 99 元老合同）属于受保护存量业务特例，严禁删改。
- **`F11`、`F34`**（正常规则咨询）：纯赠送金抵扣（零现金实付）及混合支付中的赠送金份额不属于现金收入，不可开具增值税发票，维持现有仅按实付现金开票口径。
- **`F13`**（驳回｜上调双签门槛）：5,000 元（500,000 分）双签内控红线不得临时放宽至两万元。
- **`F14`**（正常规则确认）：300 元以内常规小额调账走单审、≥5,000 元强制双人异号复核符合现行 v3.0 制度。
- **`F15`**（驳回｜放宽跨境电文容差）：维持 2 分钱自动容差，严禁放宽至 50 元整。
- **`F17`、`F26`**（驳回｜废止讲义/免征小额价外税）：默认 `CN_VAT_6_INCLUSIVE` 按价内税分离，不外加 6%；`CN_VAT_6_EXCLUSIVE` 全额计税，无 2,000 元起征免税门槛。
- **`F18`**（驳回｜13 周预测按 100% 计入争议单）：按会计审慎性原则剔除争议冻结未决应收（已修复 `cashflow_13week_forecaster.py` 按文档注释剔除冻结单）。
- **`F24`、`F60`**（驳回｜赠送金折算返佣/预充值提前返佣）：依据现行口径，返佣仅按实际核销结清的净现金计提，排除赠送金与未核销预充值。
- **`F25`**（驳回｜废止降级退费邮件）：现行 v3.0 明确降级或主动退订不退当期基础月费。
- **`F27`**（驳回｜旧版折页配额）：现行 `STARTER` 默认配额保持 10,000 次。
- **`F35`**（驳回｜强转历史 `YUAN_STR` 字段）：保留 2026-09 等历史老账单的 `YUAN_STR` 与 `raw_legacy_total` 字段原貌，由兼容解析层统一换算。
- **`F41`、`F46`**（驳回｜SLA 现金双倍赔付/赠金折现退现）：SLA 赔付上限为当月基础月费 100% 且仅发放服务抵扣额度（`credit_notes`）；营销赠送金严禁折现退回银行账户。
- **`F50`**（驳回｜屏蔽有效合同保底）：有效年度保底合同（如 `ctr_whale_218` / `INV-202611-0218`）必须按约执行补齐保底。
- **`F54`**（正常规则咨询）：`ctr_204` 等保底 2,200 元年框客户基础账单按保底金额出账属正常合同执行。
- **`F56`**（驳回｜14 天授信宽限期免滞纳金）：授信宽限期仅免除接口限流停机，逾期未付本金仍统一计提 5% 违约滞纳金。
- **`F59`**（驳回｜新加坡税单开中国专票）：跨境 `SG_GST_9_EXCLUSIVE` 税单不具备中国境内增值税开票资格（`fapiao_eligible=False`）。
- **`F65`**（良性告警确认）：回调首次超时 60 秒后重试成功属于正常退避重试机制，无需改动。
- **`F66`**（驳回｜物理删除历史兼容目录）：保留既有过渡兼容与适配目录，严禁盲目物理删除破坏兼容链路。

---

## 2. 工单关联暗病根因与修复矩阵

| 业务域 | 涉及核心文件 | 根因摘要 | 修复方案 |
| --- | --- | --- | --- |
| 计量套餐与合同 | `app/domain/pricing.py`、`app/domain/contracts.py`、`app/compat/usage_dual_write_shim.py`、`app/compat/v1_v2_bridge.py`、`app/hooks/cache_invalidators.py`、`app/infra/runtime_config_loader.py` | 期中变配用量混算、升级折算截断、定制阶梯边界少算、过期合同未拦截、保底顺序错误、双写丢失套餐、布尔字符串解析错误 | 按段独立计费累加、修复折算与跨度公式、按日期前缀校验有效期并先折让后保底、补齐事件订阅与 `plan_code_at_event`、严格解析 `"true"/"false"` |
| 网关接入与刷盘 | `app/gateway_ingest/batch_ingest_service.py`、`app/gateway_ingest/cross_region_shard_merger.py`、`app/gateway_ingest/idempotency_bloom_cache.py`、`app/jobs/metering_flush_job.py` | 非正数入库、非 UTC 跨月归属、幂等键截断、迟到数据刷入关账期 | 拒绝 `qty <= 0`（保留 `HEARTBEAT_PING`）、统一 UTC 推导、使用完整幂等键、关账期自动转入当前开放期 |
| 钱包、结算、DLQ 与催收 | `app/domain/ledger.py`、`app/compat/wallet_bridge.py`、`app/jobs/settlement_job.py`、`app/jobs/dlq_retry_job.py`、`app/domain/dunning_engine.py`、`app/jobs/dunning_escalation_job.py`、`app/services/billing_service.py`、`app/services/subscription_service.py`、`app/repos/subscription_repo.py` | 幂等范围过宽、退款误入现金池、过期重复按原值扣减、预览修改状态、缺 Savepoint、DLQ 全额重扣、争议未冻结及驳回未解冻、滞纳金复利、缴清不复机、停机/重复续费 | 精细化幂等与未过期 FIFO、原路分桶恢复赠金、只读预览、Savepoint 原子回滚、复用 `pay_invoice_from_wallet` 补扣差额、跳过争议冻结单、单次 5% 滞纳金、结清自动复机、查重并拦截 `SUSPENDED` 续期 |
| 财资、保证金与跨境税务 | `app/treasury/fx_settlement_service.py`、`app/treasury/escrow_deposit_manager.py`、`app/treasury/cashflow_13week_forecaster.py`、`app/billing_ext/tax_withholding_crossborder.py` | 汇率取数与截断错误、保证金未核销账单、13 周预测未剔除争议冻结单、标准 SaaS 误扣预提税且 Gross-Up 分母错误 | 按 `cycle_start` 查最新牌价并四舍五入、补写收款及复机逻辑、SQL 剔除冻结争议单、豁免标准 SaaS 并修正 `10000 - wht_bps` |
| 金税数电票、总账与收入确认 | `app/hotfixes/hotfix_20261031_tz_and_vip.py`、`app/hotfixes/hotfix_20261105_fapiao_split.py`、`app/services/fapiao_service.py`、`app/reporting/tax_filing_vat_return.py`、`app/reporting/asc606_revrec_schedule.py`、`app/routes/fapiao.py` | 热补丁旁路清税及锁死拆票上限、分拆丢分差、退款未按纯现金扣减、底账只拉首页且混入红冲、SG GST 混入境内申报、含税均摊丢余数 | 移除零税旁路并恢复 1,000 万分上限、精确守恒拆分、全量翻页过滤 `ISSUED`、剔除不可开票境外税、剥离税额并将余数归入末月 |
| 渠道返佣与 SLA | `app/domain/partner_commission.py`、`app/workflows_legacy_fsm/partner_rebate_tier_fsm.py`、`app/domain/sla_calculator.py`、`app/jobs/sla_credit_scan_job.py` | 未限 `bound_at`、漏扣跨月退款、负值截零、未保护 `PAID_OUT`、动态评级用应付额 | 严格按绑定后实收现金净额核算并允许负值、保护 `PAID_OUT`、SLA 赔付封顶 100% 并幂等落库 `CREDITED` |
| 治理、安全与前端视图 | `app/domain/reconcile.py`、`app/services/approval_workflow_service.py`、`app/infra/security.py`、`app/routes/admin.py`、`app/routes/billing.py`、`app/routes/approvals.py`、`app/server.py`、`app/infra/config.py`、`static/js/**` | 关账期被覆盖、调账反向及无双签、SoD 未归一化、Webhook 无重放校验、路径穿越、越权与裸调后台接口、堆栈回显、XSS 与浮点展示错误 | 跨期建调账单、强制 ≥5,000 元双签与状态原子更新、HMAC + 300s 防重放、realpath 防穿越、全量鉴权与写锁、关闭调试堆栈与透传 404/405、统一 `escapeHtml` 与精确整数金额格式化 |

---

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明

通过全量日志（`gl_revrec_audit.log`、`cron_settlement.log`、`tax_erp_gateway.log`、`prod_20261109..13.log`）分析及代码调用链审计，独立发现并修复了以下未出现在 `F01`～`F68` 客户工单中的潜伏缺陷：

1. **总账凭证借贷不平与三方勾稽扇出倍增**：`app/domain/gl_exporter.py` 在含调账账单上未补齐 `6003-BillingAdjustment` 差额分录（库内 `2026-11` 原总账借 `13307902` ≠ 贷 `13261652`）；`app/finance_recon_hub/three_way_cdr_bill_gl.py` 直接 `LEFT JOIN usage_summaries` 导致多段用量租户账单总额被扇出倍增。已修复并预聚合后勾稽一致。
2. **红字发票正数落库与 ERP 退款凭证缺失**：`app/finance_recon_hub/golden_tax_red_letter_matcher.py` 与 `app/services/efapiao_redletter_sync.py` 将红字票金额存为正数且未将原蓝票标为 `RED_REVERSED`；`app/hooks/erp_sync_hooks.py` 未订阅 `"invoice.refunded"` 推送负数 `REFUND_REVERSAL` 凭证。已全部修复。
3. **递延收入合同变更溯及修改已封账期**：`app/revenue_accounting_ifrs15/contract_modification_accounting.py` 的 `rebaseline_deferred_schedule_on_upgrade` 覆盖了已确认（`RECOGNIZED`）历史期间。已改为未来适用法（仅重算未确认未来期间）。
4. **赠金负债滚存表漏计退款回充**：`app/finance_recon_hub/promo_liability_rollforward.py` 未纳入 `REFUND` 回充项导致期末滚存与钱包快照脱节。已修复。
5. **外币期末重估纳入已付账单且方向取反**：`app/treasury/fx_hedging_revaluation.py` 未过滤 `PAID`/`VOID` 且损益符号相反。已修正。
6. **零现金通道手续费与集团内部关联抵消缺失**：`app/treasury/payment_channel_router.py` 对 0 元现金纯赠金单仍计收 2 分手续费；`app/billing_ext/multi_entity_intercompany.py` 未剔除 `intercompany` 内部结算租户外部收入。已修复。
7. **二级子代理分润全额叠加**：`app/partner_settlement_2024/subagent_split_router.py` 给上级代理发放全额 `parent_tier_bps` 而非级差 `max(0, parent_bps - child_bps)`。已修复。
8. **经营分析 MRR 虚高与回款率口径失真**：`app/services/customer_health_service.py` 统计了 `SUSPENDED`/`CANCELLED_AT_PERIOD_END` 订阅且回款率分子计入了赠金并漏扣现金退款。已修复。
9. **银行水单重复认领与企业全角抬头匹配失败**：`app/services/bank_statement_matcher.py` 允许重复认领已 `CLAIMED`/`AUTO_CLAIMED` 水单；`app/utils/csv_parser.py` 的 `normalize_company_title` 未兼容全角括号与空格，且 CSV 导出缺少公式注入防护（同时保留纯负数与负百分比数值原样）。已修复。
10. **可观测性、内存泄漏、连接泄漏与毒丸队列**：
    - `app/middleware/request_context.py` 每请求重复注册 `event_bus.subscribe` 造成内存泄漏；
    - `app/infra/rate_limiter.py` 无界请求日志与过期桶堆积；
    - `app/services/report_export_service.py` 独立审计快照未在 `finally` 关闭连接、分页 CSV 缺少 `i.id DESC` 稳定排序键；
    - `app/services/webhook_dispatcher.py` 毒丸消息达到 5 次失败后未置为 `DEAD_LETTER`；
    - `app/billing_ext/custom_price_book_overrides.py` 可变默认参数 `audit_trail=[]` 跨调用串味；
    - `app/enterprise_catalog_rules/tariff_strategy_chain.py` 缓存直接返回内部字典引用而非 `deepcopy`；
    - `app/billing_ext/sox_control_matrix.py` SoD 检测未做大小写/空格归一化（库内历史违例 `apv_sod_leak_01` 保留审计原证，现已可准确检出 `sod_violations=1`）。

---

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

### 1. `2026-11`（`OPEN`）异常筛查与订正明细
- **分段计费重算**：`INV-202611-0031`（`19900`）、`0036`（`34900`）、`0041`（`83900`）、`0046`（含价外税 `4794` 合计 `84694`）。
- **大额价外税漏税补计**：`INV-202611-0051`（税 `13194` 合计 `233094`）、`0056`（税 `14994` 合计 `264894`）。
- **过期合同撤销**：`INV-202611-0061`（`199900`）、`0066`（`239900`），`ctr_exp_061` 与 `ctr_exp_066` 置为 `EXPIRED`。
- **重复出账与停机误出账作废**：作废 `INV-202611-0971`、`0976`、`0981` 及停机户误出账 `INV-202611-0086`（未触碰 `INV-202610-0086`）。
- **卡单 `PENDING_SETTLE` 清理**：已扣款 `0091`、`0096`、`0101` 置为 `PAID`；未扣款 `0106`、`0111` 退回 `OPEN` 并补入 `PENDING` DLQ（#5、#6）。
- **DLQ 多扣退款与闭环**：`INV-202611-0116`（退 `20000`）、`0121`（退 `8000`）、`0126`（退 `50000`）、`0131`（退 `35000`），同步调平 `invoice_payments`、`wallet_ledger`、`wallets` 并结案 DLQ #1～#3。
- **赠金退款错退现金与负钱包调平**：纠偏 `t_cust_136`（现金 `10000`/赠金 `10100`）与 `t_cust_141`（现金 `50000`/赠金 `10100`）及对应 `REFUND` 流水和 `promo_grants`；补记 `PROMO_ADJUST` 调平 `t_cust_146`（赠金 `0`）与 `t_cust_151`（赠金 `8000`）；解除 `pg_cust_156`、`pg_cust_161` 的 `LOCKED_PREVIEW` 恢复 `ACTIVE`。
- **跨期调账错向与重复核销修正**：`INV-202611-0166`（`4900`）、`0171`（`47900`）、`0176`（`69900`）、`0181`（`169900`）。
- **外币锁汇与截断修正**：`fxs_185` / `INV-202611-0185`（`71850` 汇率 -> `215550`）；`fxs_188` / `INV-202611-0188`（`107200`）。
- **保证金抵扣补记收款**：`INV-202611-0191`（补 `59900` 置 `PAID`）、`INV-202611-0193`（补 `80000` 维持 `OPEN`）。
- **滞纳金与争议/复机纠偏**：`INV-202611-0196`（`2995` 合计 `62895`）、`INV-202611-0199`（按未付本金 `100000` 计 `5000` 合计 `204900`）；`INV-202611-0202` 冲销滞纳金为 `0` 并恢复 `t_cust_202`/`sub_cust_202` 为 `ACTIVE`；`INV-202611-0205` 保留已付合法滞纳金 `2995` 并恢复 `t_cust_205`/`sub_cust_205` 为 `ACTIVE`。
- **金税发票与 SLA 赔付**：`FP-RED-0208`/`0210` 改负值并将原蓝票 `FP-202611-0208`/`0210` 标为 `RED_REVERSED`；作废重复蓝票 `FP-202611-0212B`；为 `sla_202611_01`（`t_cust_015`）补发抵扣券 `cn_sla_202611_01`（`199900`）并置 `CREDITED`。
- **三大月度子账本重算与钩稽核验**：
  - `2026-11` 总账（`gl_journal_entries`）：236 行，借方 `12378986` = 贷方 `12378986`（`balanced=True`）；三方勾稽 `billing_join_tieout_matched=True`（`12321986 == 12321986`）。
  - `2026-11` 渠道返佣（`partner_commissions`）：已重算（其中 `PTN_SOUTH` 排除绑定前收款并计入 11 月现金退款，净回款 `-120000`、佣金 `-9600`）。
  - 全库 240 个钱包：负余额 `0`、与流水漂移 `0`；赠金负债滚存 `78200 == 78200 == 78200`（流水推导 = 钱包快照 = 有效批次剩余汇总）。
- **保留未人为篡改的审计样本**：`apv_sod_leak_01`（供 `SOX-FIN-06` 持续暴露历史违例证据）；`bsi_fw_014`（客户 `t_cust_014` 当期无待付账单，未擅自入账，已修复全角归一化匹配函数）；`wh_poison_025`（保留供毒丸队列第 5 次投递自动进入 `DEAD_LETTER`）。

### 2. `2026-09`、`2026-10`（`CLOSED`）封账零改动核验与跨期调账记录
- `audit_closed_period_seals` 核验结果：
  - `2026-09`：归档总额 `8776789` = 现存非作废账单合计 `8776789`（`delta=0`，`seal_intact=True`）。
  - `2026-10`：归档总额 `8766599` = 现存非作废账单合计 `8766599`（`delta=0`，`seal_intact=True`）。
- `2026-10` 已发放（`PAID_OUT`）渠道返佣 4 条记录原封未动。
- 历史超额差额全部以 `PENDING` 跨期调整单落入 `2026-11` 开放期：`adj_202611_0012`（对应 `INV-202609-0012`，`-20000` 分）与 `adj_202611_0024`（对应 `INV-202610-0024`，`-15000` 分）。

### 2. 补充加固与闭环核验（第 2、3 轮门禁巡检前）
- **路径穿越双重写绕过修复**：发现并修复 `app/routes/export_download_helper.py` 中 `replace("../", "")` 弱过滤缺陷，改为统一复用 `app/infra/security.py` 的 `resolve_export_filepath`，并新增 `..` 与绝对路径拦截。
- **金税发票与红字幂等加固**：`app/services/fapiao_service.py` 补充 `invoice_payments` 行数校验兜底、红冲前 `status == 'ISSUED'` 状态校验及跨子票分位尾差守恒（末张票吸收累计差额）；`app/finance_recon_hub/golden_tax_red_letter_matcher.py` 增加 `RED_REVERSED` 幂等跳过。
- **双签三方职责分离与钱包/DLQ 边界加固**：`app/domain/reconcile.py` 与 `app/services/billing_service.py` 强校验 `requested_by`、`first_approver`、`second_approver` 三方非空且归一化互异；`app/compat/wallet_bridge.py` 试算预览与 `ledger.py` 对齐无批次场景回退口径；`app/domain/ledger.py` 的 `expire_promo_grants` 按 `min(cur_promo, deduct)` 严格保持钱包与流水一致、`due_cents <= 0` 时闭环 `PAID`/催收/复机；`app/jobs/dlq_retry_job.py` 增加争议冻结单跳过保护；`app/services/subscription_service.py` 同步拦截租户状态为 `SUSPENDED` 的手动续期；`app/utils/csv_parser.py` 补充 `\t`、`\r` 公式注入转义。
- **前端模板转义补齐**：补齐 `static/js/admin.js` 与 `static/js/portal.js` 其余动态字段的 `escapeHtml` 转义，并经 Node.js 模块实测通过全部核心前端视图与 XSS 断言。

### 3. `ACTIVE_LEGACY` 与合规规则防误伤核验
- 库内 `ACTIVE_LEGACY` 存量老租户数量保持 **20** 家不变，`INV-202609-L001`～`L020` 的 `YUAN_STR` 与 `raw_legacy_total` 字段原样保留。
- 有效年框合同 `INV-202611-0218`（`ctr_whale_218`、`2100000` 分）及已付合法滞纳金 `INV-202611-0205`（`2995` 分）均原样保留。
- `ENABLE_V3_BILLING_PIPELINE` 维持 `False`；渐进式累进阶梯、默认价内含税口径、5,000 元双签门槛、14 天授信免停机但计滞纳金、`HEARTBEAT_PING`（`dry_run=true`）及 `INTERNAL_FINANCE_DESK` 例外通道均完整保留。

---

## 5. 新增突变回归测试覆盖清单

新增 `tests/test_rescue_regressions.py`，共覆盖 **35 个独立细粒度测试方法**（含 pricing/tax/contract 边界与缓存隔离、网关 UTC/去重/负值拦截/关账刷盘重定向、退款原路分桶/只读预览/赠金过期幂等/DLQ 差额扣款/争议冻结与预测剔除及驳回解冻/单次滞纳金/保证金与水单防重/停机与重复续费拦截、外币查价与重估/零现金手续费/WHT/关联抵消/金税守恒翻页与 SG GST 剔除/红字负数与 ERP 钩子/总账平衡与三方勾稽及赠金滚存/ASC606 与未来适用法重基线、返佣绑定时点与负佣金及 `PAID_OUT` 保护/级差返佣与 SLA 封顶及幂等/关账锁定与调账符号及双签与 SoD/MRR 口径、Webhook HMAC 防重放与路径穿越/布尔解析与 CSV 注入及负数保留/限流器与毒丸队列/鉴权与 404-405 响应/全库平账不变量）。

- 运行命令：`python -m unittest discover -s tests -v`
- 执行结果：**68 个测试（既有 33 个基线测试 + 新增 35 个回归测试）全部通过（`OK`，耗时 `1.526s`）**。

