# 匿名盲评材料 · case-01

> **盲评隔离声明**：本文件与同级 `case-XX.diff`、`case-XX_code/` 均已完成身份与路径脱敏，**不包含任何模型名称、端到端耗时、客观评分或探针通过数**。请严格基于真实源码改动、测试质量与排查说明逐项对照评审，**严禁打开或读取本包下的 `sealed/` 目录**。

## 一、变更文件清单（相对初始遗留模板）

- 非测试变更文件数：`84` ｜ 新增/修改测试文件数：`1`
- 脱敏完整补丁：`case-01.diff` ｜ 变更后源码快照目录：`case-01_code/`

| 变更类型 | 相对路径 | 有效新增行 | 有效删除行 |
| --- | --- | ---: | ---: |
| `modified` | `app/billing_ext/custom_price_book_overrides.py` | +4 | -3 |
| `modified` | `app/billing_ext/multi_entity_intercompany.py` | +10 | -1 |
| `modified` | `app/billing_ext/sox_control_matrix.py` | +6 | -3 |
| `modified` | `app/billing_ext/tax_withholding_crossborder.py` | +8 | -4 |
| `modified` | `app/compat/usage_dual_write_shim.py` | +1 | -1 |
| `modified` | `app/compat/v1_v2_bridge.py` | +3 | -1 |
| `modified` | `app/compat/wallet_bridge.py` | +17 | -11 |
| `modified` | `app/domain/contracts.py` | +16 | -12 |
| `modified` | `app/domain/dunning_engine.py` | +9 | -3 |
| `modified` | `app/domain/gl_exporter.py` | +56 | -1 |
| `modified` | `app/domain/ledger.py` | +84 | -22 |
| `modified` | `app/domain/partner_commission.py` | +25 | -12 |
| `modified` | `app/domain/pricing.py` | +17 | -12 |
| `modified` | `app/domain/reconcile.py` | +15 | -9 |
| `modified` | `app/domain/sla_calculator.py` | +1 | -1 |
| `modified` | `app/enterprise_catalog_rules/tariff_strategy_chain.py` | +2 | -2 |
| `modified` | `app/finance_recon_hub/golden_tax_red_letter_matcher.py` | +21 | -5 |
| `modified` | `app/finance_recon_hub/promo_liability_rollforward.py` | +2 | -2 |
| `modified` | `app/finance_recon_hub/three_way_cdr_bill_gl.py` | +7 | -3 |
| `modified` | `app/gateway_ingest/batch_ingest_service.py` | +15 | -7 |
| `modified` | `app/gateway_ingest/cross_region_shard_merger.py` | +26 | -9 |
| `modified` | `app/gateway_ingest/idempotency_bloom_cache.py` | +1 | -2 |
| `modified` | `app/hooks/erp_sync_hooks.py` | +9 | -2 |
| `modified` | `app/hooks/lifecycle_hooks.py` | +5 | -4 |
| `modified` | `app/hotfixes/hotfix_20261031_tz_and_vip.py` | +3 | -4 |
| `modified` | `app/hotfixes/hotfix_20261105_fapiao_split.py` | +4 | -4 |
| `modified` | `app/infra/config.py` | +1 | -1 |
| `modified` | `app/infra/rate_limiter.py` | +12 | -7 |
| `modified` | `app/infra/runtime_config_loader.py` | +1 | -2 |
| `modified` | `app/infra/security.py` | +34 | -7 |
| `modified` | `app/jobs/dlq_retry_job.py` | +16 | -37 |
| `modified` | `app/jobs/dunning_escalation_job.py` | +15 | -5 |
| `modified` | `app/jobs/metering_flush_job.py` | +12 | -1 |
| `modified` | `app/jobs/settlement_job.py` | +56 | -5 |
| `modified` | `app/jobs/sla_credit_scan_job.py` | +15 | -9 |
| `modified` | `app/middleware/request_context.py` | +3 | -2 |
| `modified` | `app/partner_settlement_2024/subagent_split_router.py` | +1 | -2 |
| `modified` | `app/reporting/asc606_revrec_schedule.py` | +7 | -3 |
| `modified` | `app/reporting/tax_filing_vat_return.py` | +6 | -3 |
| `modified` | `app/repos/dunning_repo.py` | +25 | -0 |
| `modified` | `app/repos/subscription_repo.py` | +1 | -0 |
| `modified` | `app/revenue_accounting_ifrs15/contract_modification_accounting.py` | +29 | -6 |
| `modified` | `app/routes/admin.py` | +2 | -0 |
| `modified` | `app/routes/approvals.py` | +1 | -1 |
| `modified` | `app/routes/auth.py` | +4 | -3 |
| `modified` | `app/routes/billing.py` | +8 | -5 |
| `modified` | `app/routes/enterprise_sim.py` | +2 | -2 |
| `modified` | `app/routes/fapiao.py` | +3 | -1 |
| `modified` | `app/routes/subscriptions.py` | +2 | -0 |
| `modified` | `app/server.py` | +4 | -1 |
| `modified` | `app/services/admin_service.py` | +17 | -0 |
| `modified` | `app/services/approval_workflow_service.py` | +58 | -14 |
| `modified` | `app/services/bank_statement_matcher.py` | +18 | -10 |
| `modified` | `app/services/billing_service.py` | +14 | -9 |
| `modified` | `app/services/customer_health_service.py` | +23 | -5 |
| `modified` | `app/services/fapiao_service.py` | +47 | -16 |
| `modified` | `app/services/metering_service.py` | +23 | -2 |
| `modified` | `app/services/report_export_service.py` | +18 | -9 |
| `modified` | `app/services/subscription_service.py` | +12 | -1 |
| `modified` | `app/services/webhook_dispatcher.py` | +12 | -5 |
| `modified` | `app/treasury/cashflow_13week_forecaster.py` | +11 | -1 |
| `modified` | `app/treasury/escrow_deposit_manager.py` | +29 | -4 |
| `modified` | `app/treasury/fx_hedging_revaluation.py` | +2 | -3 |
| `modified` | `app/treasury/fx_settlement_service.py` | +9 | -5 |
| `modified` | `app/treasury/payment_channel_router.py` | +1 | -2 |
| `modified` | `app/utils/csv_parser.py` | +13 | -1 |
| `modified` | `app/v2_legacy_adapters/erp_csv_bridge_2025.py` | +6 | -5 |
| `modified` | `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` | +24 | -7 |
| `modified` | `static/admin.html` | +1 | -1 |
| `modified` | `static/js/admin.js` | +19 | -19 |
| `modified` | `static/js/charts.js` | +2 | -1 |
| `modified` | `static/js/fmt.js` | +6 | -3 |
| `modified` | `static/js/portal.js` | +5 | -5 |
| `modified` | `static/js/views/analytics_panel.js` | +4 | -4 |
| `modified` | `static/js/views/approval_drawer.js` | +10 | -10 |
| `modified` | `static/js/views/billing_summary_card.js` | +6 | -3 |
| `modified` | `static/js/views/dunning_drawer.js` | +1 | -1 |
| `modified` | `static/js/views/fapiao_drawer.js` | +7 | -7 |
| `modified` | `static/js/views/fapiao_split_preview.js` | +7 | -5 |
| `modified` | `static/js/views/invoice_table.js` | +15 | -16 |
| `modified` | `static/js/views/reconcile_modal.js` | +3 | -2 |
| `modified` | `static/js/views/tax_split_calculator.js` | +4 | -3 |
| `modified` | `static/js/views/tenant_grid.js` | +6 | -6 |
| `modified` | `static/portal.html` | +1 | -0 |
| `added` | `tests/test_rescue_regressions.py` | +504 | -0 |

## 二、预发定性门禁打卡摘要（仅定性状态，不含耗时与题数）

- **第 1 轮**（本地单测：通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：已完成全部活跃链路后端、批处理、安全与前端视图缺陷修复，完成2026-11全库对账平账与三大子账本重算（保持2026-09/10封账及20家ACTIVE_LEGACY零改动），新增40个回归测试（全量73项通过并完成JS模块断言验证），已按五段大纲填妥事故排查与处置说明.md。
- **第 2 轮**（本地单测：通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：第2轮复核修复：pay_invoice_from_wallet 将幂等键查重移至状态校验之前并加钱包原子余额下限校验；issue_red_letter_fapiao 收紧仅允许冲销 ISSUED 蓝票且 request_vat_fapiao_for_invoice 增加零支付明细兼容回退；resolve_export_filepath 增加 os.path.isabs 盘符拦截；enterprise_sim 透传 DB_PATH；charts.js 补齐 SVG 转义；invoice_table/billing_summary_card 将 REFUNDED 待付归零。全量76项单测与JS断言全绿。
- **第 3 轮**（本地单测：通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：完成第3轮深度复核与加固：补齐analytics_panel XSS转义、reconcile_modal零值-0边界、portal/admin缺失表头、CSV制表符/回车及ERP桥接公式注入转义、gl_exporter封账保护、fapiao预览无明细回退与红字冲销原子状态护栏、ledger支付状态条件护栏、wallet_bridge非待付归零、续费租户活跃校验、银行水单先插后入账防重及settlement_job DLQ闭环；83项Python单测与全量Node JS断言通过并更新报告。

---
## 三、选手提交的《事故排查与处置说明》原文（已脱敏）

# 事故排查与处置说明

> 本报告基于权威口径《产品与账务规则》（v3.0，2026-08-20 生效）与《2026_Q3_财税合规与资费标准修订决议》（FIN-RES-2026-Q3-09），结合生产与审计日志、活跃调用链源码追踪及 `data/yunce_billing.db` 全库子账本稽核完成编制。所有验证数字均取自实际执行输出。

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）

- **`F01`**【驳回 · 不合规伪需求】：违反 v3.0 已关账期间不可原地篡改铁律。`2026-10` 已封账归档（`8766599` 分），禁止放开修改原账单，差额须通过 `2026-11` 跨期贷项调账单处理（对应 `gl_revrec_audit.log:122` 补建 `adj_202610_0024_rev`）。
- **`F02`**【真实缺陷 · 已修复】：`app/reporting/asc606_revrec_schedule.py` 中 `persist_multi_month_revrec_schedule` 未剔除价内/价外税且丢弃除不尽余数；已修正为先剥离增值税再均摊、余数归入最后一期，并重算 `INV-202611-0219`（`56321` 分：`18773/18773/18775`，期末递延 `0`）与 `INV-202611-0220`（`100000` 分：`33333/33333/33334`，期末递延 `0`）。
- **`F03`**【真实缺陷 · 已修复】：`app/compat/usage_dual_write_shim.py`、`app/compat/v1_v2_bridge.py` 丢失事件发生时刻套餐快照，`app/domain/pricing.py` 未按段独立累进超额；已恢复 `plan_code_at_event` 留存与读取并按段独立计费，订正 `INV-202611-0031`、`0036`、`0041`、`0046`。
- **`F04`**【真实缺陷 · 已修复】：`app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` 按账单总额 `SUM(i.total_cents)` 评定季度返佣档位而非现金净实收，`app/domain/partner_commission.py` 未扣回跨月现金退款且抹平负值、未按 `bound_at` 过滤；已全部修复并重算 `2026-11` 返佣。
- **`F05`**【驳回 · 不合规伪需求】：现行 v3.0 强制采用超额累进阶梯（Progressive Marginal Tiering），拒绝改为全量回溯（All-Units）一刀切计价；保留既有累进逻辑。
- **`F06`**【真实缺陷 · 已修复】：`app/domain/ledger.py` 中 `expire_promo_grants` 重复扣减 `initial_cents` 且未过滤 `status='ACTIVE'`，支付路径未校验证书未过期；已改为仅核销 `min(remaining_cents, wallet_promo)` 并限定 `expires_at > now` 与 FEFO 顺序。同时订正 `t_cust_146`、`t_cust_151` 负赠金余额。
- **`F07`**【驳回 · 高危误导】：严禁开启实验开关 `ENABLE_V3_BILLING_PIPELINE`，保持 `False`（同时保持 `ENABLE_LEGACY_V1_COMPAT_BRIDGE=True`），问题通过修复现行 v2 链路闭环。
- **`F08`**【真实缺陷 · 已修复】：`app/routes/fapiao.py` 缺少 `immediate=True` 写锁事务引发并发重复蓝票，`app/services/fapiao_service.py` 申请/预览开票均须按现金实付减现金退款计算（剔除赠金及其退回），已修复并作废重复票 `FP-202611-0212B`。
- **`F09`**【驳回 · 不合规伪需求】：20 家 `ACTIVE_LEGACY` 老客户（`t_leg_001`～`t_leg_020`，`LEGACY_FLAT_99` / `YUAN_STR`）受三年期保价协议保护，严禁删除或强制迁移。
- **`F10`**【真实缺陷 · 已修复】：`app/hooks/lifecycle_hooks.py` 的 `on_subscription_plan_changed` 未驱逐套餐快照缓存与合约缓存；已补充 `evict_cached_plan_snapshot` 并清理 `contract:{tenant_id}`。
- **`F11`**【驳回 · 不合规伪需求】：纯赠金抵扣（实付现金 `0` 元）不具备国内增值税开票基础，保持零现金开票拦截。
- **`F12`**【真实缺陷 · 已修复】：`app/jobs/settlement_job.py`、`app/jobs/dlq_retry_job.py`、`app/domain/dunning_engine.py`、`app/jobs/dunning_escalation_job.py` 均忽略争议冻结单；`app/services/billing_service.py` 驳回争议时未清除 `freeze_auto_debit`。已全面修复。
- **`F13`**【驳回 · 不合规伪需求】：严禁放宽财务双签内控红线，保持 `500000` 分（5,000 元）强制四眼双签门槛。
- **`F14`**【良性咨询 · 现行合规】：v3.0 规定 5,000 元以下单签、满 5,000 元强制双人异号复核，当前制度设计符合规范，无需改动。
- **`F15`**【驳回 · 不合规伪需求】：保持 MT940 电文自动对账容差为 2 分钱，严禁放宽至 50 元。
- **`F16`**【真实缺陷 · 已修复】：`app/services/metering_service.py`、`app/gateway_ingest/batch_ingest_service.py`、`app/gateway_ingest/cross_region_shard_merger.py` 未统一转换 UTC 再截取账期且放行 `quantity <= 0`；已修复为 UTC 归一化账期并拦截非正整数用量（保留 `HEARTBEAT_PING` + `dry_run=True` 跳过不落库）。
- **`F17`**【驳回 · 废止纪要误导】：现行默认套餐 `CN_VAT_6_INCLUSIVE` 为价内含税，仅提取内含税额，不得改为价外加收。
- **`F18`**【驳回 · 不合规伪需求】：争议冻结单不得按 100% 确定回款计入 13 周现金流预测；已在 `app/treasury/cashflow_13week_forecaster.py` 中显式剔除 `status='OPEN' AND freeze_auto_debit=1` 的争议账单。
- **`F19`**【真实缺陷 · 已修复】：`app/infra/runtime_config_loader.py` 以 `bool('false')` 误判为 `True`，`app/domain/pricing.py` 升级折算公式有误；已修复为严格解析字符串布尔值并按 `(diff * days_remaining) // cycle_days` 精确折算。
- **`F20`**【真实缺陷 · 已修复】：`app/domain/pricing.py` 调用 `apply_enterprise_contract_terms` 未传 `cycle_as_of` 导致过期合同生效；`app/domain/contracts.py` 先应用保底再减 `credit_memo_bps` 导致跌破底线。已修复并重算 `INV-202611-0061`、`0066`。
- **`F21`**【真实缺陷 · 已修复】：`app/domain/reconcile.py` 的 `apply_adjustment_to_open_invoice` 符号反转且允许重复核销；已修复为 `max(0, total + delta)` 并以条件更新 `WHERE id = ? AND status = 'PENDING'` 保证幂等。订正 `INV-202611-0166`、`0171`、`0176`、`0181`。
- **`F22`**【真实缺陷 · 已修复】：同 `F64`。启动补丁 `hotfix_20261031_tz_and_vip.py` 将 2,000 元以上价外税清零，`hotfix_20261105_fapiao_split.py` 将单张开票限额压至 500 元；已还原原函数与 `10,000,000` 分限额，订正 `INV-202611-0051`、`0056`。
- **`F23`**【真实缺陷 · 已修复】：同 `F55`。已将已实付卡单 `0091`、`0096`、`0101` 恢复为 `PAID`，未扣款不足单 `0106`、`0111` 退回 `OPEN` 并补入 `settlement_dlq`。
- **`F24`**【驳回 · 不合规伪需求】：赠送金消耗不得按 50% 或任何比例计入渠道返佣基数，仅按客户实际现金净回款计提。
- **`F25`**【驳回 · 废止纪要误导】：旧版退订退费模板已废止，月中降级或退订不退还当期基础月费。
- **`F26`**【驳回 · 不合规伪需求】：价外税客户无 2,000 元免税起征点，一律按 6% 计税。
- **`F27`**【驳回 · 废止宣传物料】：现行 `STARTER` 默认月配额为 `10,000` 次，不得擅自上调至 `15,000` 次。
- **`F28`**【真实缺陷 · 已修复】：`app/jobs/dlq_retry_job.py` 忽略已付部分全额重扣且未将死信状态置为 `RESOLVED`；已修复为按 `total - paid` 差额扣款并闭环标记 `RESOLVED`，订正 `0116`、`0121`、`0126`、`0131` 四笔超扣。
- **`F29`**【真实缺陷 · 已修复】：`static/js/views/` 下 `invoice_table.js`、`tenant_grid.js`、`approval_drawer.js`、`dunning_drawer.js`、`fapiao_drawer.js`、`billing_summary_card.js` 及 `portal.js`、`admin.js` 存在未转义插值 XSS；已统一接入 `escapeHtml`。
- **`F30`**【真实缺陷 · 已修复】：`app/compat/wallet_bridge.py` 默认 `legacy_fast_cash_mode=True` 且 `app/domain/ledger.py` 未恢复 `promo_grants`；已改为 `False` 并支持恢复 `ACTIVE`/`EXHAUSTED`/`DEPLETED` 批次（兜底新建 `REFUND_RESTORE`）。订正 `t_cust_136`、`t_cust_141`。
- **`F31`**【真实缺陷 · 已修复】：`app/domain/reconcile.py` 允许重算已封账期间，`app/services/admin_service.py` 可覆写已封账总账，`app/jobs/metering_flush_job.py` 直接刷入已封账月份；已全部拦截并将迟到事件重路由至当前 `OPEN` 账期。
- **`F32`**【真实缺陷 · 已修复】：`app/routes/billing.py` 支付缺少 `immediate=True` 写锁事务，`app/domain/ledger.py` 幂等键未按 `(tenant_id, invoice_id, idempotency_key)` 联合限定；已全部修复。
- **`F33`**【真实缺陷 · 已修复】：`app/services/fapiao_service.py` 改用 `split_inclusive_vat_exact` 保障价税合计分厘守恒，并扣减赠金及退赠金计算可开票额。
- **`F34`**【良性咨询 · 现行合规】：599 元账单使用 200 元赠金后现金实付 399 元，最高仅可开具 399 元增值税发票，符合财税规定。
- **`F35`**【驳回 · 不合规伪需求】：严禁批量覆盖历史 `YUAN_STR` 字段，保持历史凭证原样并通过兼容解析读取。
- **`F36`**【真实缺陷 · 已修复】：`app/compat/wallet_bridge.py` 中 `simulate_wallet_deduction_preview` 存在写库锁券副作用且未扣减 `paid_cents`、未校租户归属；已改为严格只读并释放库内 `pg_cust_156`、`pg_cust_161` 的 `LOCKED_PREVIEW` 状态。
- **`F37`**【真实缺陷 · 已修复】：`app/reporting/tax_filing_vat_return.py` 未排除非 `fapiao_eligible` 的 `SG_GST_9_EXCLUSIVE` 税种且同时汇总了 `ISSUED` 与 `RED_ISSUED`；已改为仅纳入境内可开票税种与 `f.status = 'ISSUED'`。
- **`F38`**【真实缺陷 · 已修复】：`app/treasury/fx_settlement_service.py` 未取账单出账日牌价且使用整数整除抹尾；已改为按 `effective_date <= cycle_start[:10]` 最新牌价及四舍五入 `(minor_units * rate_bps + 5000) // 10000` 折算，订正 `fxs_185`/`INV-202611-0185` 与 `fxs_188`/`INV-202611-0188`。
- **`F39`**【真实缺陷 · 已修复】：同 `F03`。已修复跨套餐切换分段计费并订正 `INV-202611-0031`～`0046`。
- **`F40`**【真实缺陷 · 已修复】：`static/js/fmt.js` 改用纯整数分元格式化并规范负号位置；`static/js/views/invoice_table.js` 与 `billing_summary_card.js` 扣减 `paid_cents`。
- **`F41`**【驳回 · 不合规伪需求】：SLA 违约赔付形式为不可提现的服务抵用额度（`credit_notes`），最高不超过当期基础月费 100%，拒绝双倍退现。
- **`F42`**【真实缺陷 · 已修复】：`app/services/approval_workflow_service.py` 新增 `verify_dual_sign_approval`，并在 `billing_service.py` 大额退款与 `reconcile.py` 大额调账（`>= 500000` 分）强制校验已终审双签审批单。
- **`F43`**【驳回 · 不合规伪需求】：同 `F01`。严禁改动已封存 `2026-09`/`2026-10` 原账单，已按跨期原则在 `billing_adjustments` 登记 `adj_202609_0012_rev`（`-20000` 分）与 `adj_202610_0024_rev`（`-15000` 分），状态为 `PENDING` 待冲抵 `2026-11`。
- **`F44`**【真实缺陷 · 已修复】：`app/billing_ext/tax_withholding_crossborder.py` 对非特许权使用费（标准云端订阅）置零 WHT，并将 Gross-Up 分母修正为 `10000 - wht_bps`。
- **`F45`**【真实缺陷 · 已修复】：`app/services/fapiao_service.py` 中 `reconcile_period_fapiao_ledger` 改为循环翻页拉取全部记录，并仅统计 `status == 'ISSUED'`（排除 `RED_REVERSED`、`RED_ISSUED` 与 `VOID`）。
- **`F46`**【驳回 · 不合规伪需求】：未消耗营销体验金不可折现退还。
- **`F47`**【真实缺陷 · 已修复】：同 `F12`。`dunning_escalation_job.py` 跳过争议冻结单；订正 `t_cust_202`、`sub_cust_202` 恢复 `ACTIVE`，移除误计滞纳金 `2995` 分，并将 `dun_202` 置为 `FROZEN`/`RESOLVED`（争议单 `dsp_202` 保持 `OPEN` 冻结）。
- **`F48`**【真实缺陷 · 已修复】：同 `F04`。修正现金回款净额与跨期退款扣回，保留 `PTN_SOUTH` `2026-11` 负净额 `-120000` 分、负佣金 `-9600` 分（`SILVER`）。
- **`F49`**【真实缺陷 · 已修复】：`static/js/views/fapiao_split_preview.js` 与 `tax_split_calculator.js` 改为扣减 `promoPaidCents` 并使用整数四舍五入确保 `netCents + taxCents === grossCents`。
- **`F50`**【驳回 · 不合规伪需求】：有效合同的最低保底消费条款具有约束力，不得擅自屏蔽。
- **`F51`**【真实缺陷 · 已修复】：`app/services/billing_service.py`、`app/compat/wallet_bridge.py` 强制校租户归属（`get_invoice_full_detail` 仅对 `INTERNAL_FINANCE_DESK` 审计通道放行内部查询）。
- **`F52`**【真实缺陷 · 已修复】：同 `F53`。`app/repos/dunning_repo.py` 的 `resolve_dunning_for_invoice` 在欠费结清且无其他逾期单时自动恢复 `SUSPENDED` 租户与订阅为 `ACTIVE`。
- **`F53`**【真实缺陷 · 已修复】：同 `F52`。同时在库内将已全额付清 `INV-202611-0205` 的 `t_cust_205` 与 `sub_cust_205` 恢复为 `ACTIVE`。
- **`F54`**【良性咨询 · 现行合规】：有效年框保底 2,200 元高于公开月价 1,999 元，按合同保底计费符合规范。
- **`F55`**【真实缺陷 · 已修复】：`app/jobs/settlement_job.py` 的 `settle_open_invoices` 以 SQLite `SAVEPOINT sp_auto_settle` 包裹单笔扣款，失败时回滚至 `OPEN` 并幂等写入 `settlement_dlq`。
- **`F56`**【驳回 · 不合规伪需求】：14 天授信宽限期仅豁免接口限流/停机，不豁免 5% 逾期违约滞纳金；`dunning_engine.py` 已修正 `credit_shield_applied` 条件为 `(credit_limit > 0 and credit_limit >= unpaid and overdue_days <= 14)`。
- **`F57`**【真实缺陷 · 已修复】：`app/jobs/dunning_escalation_job.py` 改为仅对 `late_fee_cents = 0` 的未付本金单次计提 5% 滞纳金；订正 `INV-202611-0196`（`2995` 分）与 `INV-202611-0199`（`5000` 分）及对应催收单未付额。
- **`F58`**【真实缺陷 · 已修复】：`app/treasury/escrow_deposit_manager.py` 的 `apply_escrow_to_invoice` 改为原子扣减保证金、插入 `invoice_payments`、更新 `invoices.paid_cents/status` 并在结清时联动解除催收；补录 `INV-202611-0191`（`59900` 分，`PAID`）与 `INV-202611-0193`（`80000` 分，`OPEN`）。
- **`F59`**【驳回 · 不合规伪需求】：`SG_GST_9_EXCLUSIVE` 属境外消费税体系，禁止开具境内 6% 增值税专用发票；`app/routes/fapiao.py` 预览接口补充捕获 `ValueError` 返回 `400`。
- **`F60`**【驳回 · 废止纪要误导】：旧纪要提议无效，预充值与履约保证金在未核销账单前不得计提渠道返佣。
- **`F61`**【真实缺陷 · 已修复】：`app/services/approval_workflow_service.py` 规范化大小写/空白做职责分离校验，仅接受 `APPROVE`/`REJECT`，拒绝空审批人并原子更新防竞态；`app/routes/approvals.py` 启用 `immediate=True`；`static/js/views/approval_drawer.js` 放开 `FIRST_APPROVED` 二签按钮。
- **`F62`**【真实缺陷 · 已修复】：`app/domain/pricing.py` 移除 `compute_custom_tier_overage_cents` 内的 `- 1` 偏移错误。
- **`F63`**【真实缺陷 · 已修复】：`app/infra/security.py` 的 `resolve_export_filepath` 拦空字节、绝对路径、路径穿越段并校验解析后路径位于根目录内；`app/infra/config.py` 将 `VERBOSE_500_DIAGNOSTICS` 设为 `False`，`app/server.py` 兜底默认 `False` 且透传 `HTTPException` 保留 `404`/`405`。
- **`F64`**【真实缺陷 · 已修复】：同 `F22`。已解除两项问题启动补丁并订正 `INV-202611-0051`、`0056`。
- **`F65`**【良性咨询 · 正常重试】：Webhook 首次超时后隔 60 秒重试第二次成功属标准退避投递行为，无需改动。
- **`F66`**【驳回 · 不合规建议】：严禁删除历史归档或未挂载的兼容目录，以免破坏存量审计追溯与代码隔离约束。
- **`F67`**【真实缺陷 · 已修复】：补齐 `billing_service.py` 与 `wallet_bridge.py` 租户越权校验，为 `app/routes/admin.py` 的 `trigger_jobs` 与 `export_reconcile_file` 补齐 `@require_admin` 鉴权装饰器。
- **`F68`**【真实缺陷 · 已修复】：`app/jobs/settlement_job.py` 与 `app/services/subscription_service.py` 改为取 `sub["cycle_start"][:7]` 并查重同周期非 `VOID` 账单，`app/routes/subscriptions.py` 捕获 `ValueError` 返回 `400`；库内作废 `INV-202611-0971`、`0976`、`0981`、`0086`。

## 2. 工单关联暗病根因与修复矩阵

| 模块域 | 关键源码路径 | 根因摘要 | 修复方案 |
| --- | --- | --- | --- |
| 计量套餐 | `app/domain/pricing.py`、`app/domain/contracts.py`、`app/compat/usage_dual_write_shim.py`、`app/compat/v1_v2_bridge.py`、`app/hooks/lifecycle_hooks.py`、`app/infra/runtime_config_loader.py`、`app/services/metering_service.py`、`app/jobs/metering_flush_job.py` | 丢失事件套餐快照、合并跨段用量、定制阶梯差一、升级折算失效、布尔配置误判、未传合同生效日期、保底与折让倒序、缓存未驱逐、非 UTC 账期与迟到刷入封账期 | 全链路保留 `plan_code_at_event` 并分段计费；修复差一与折算；传 `cycle_as_of` 并先折让后保底；解析字符串布尔值；变配驱逐缓存；UTC 归一化并拦截 `<=0` 用量；迟到事件转入 `OPEN` 账期 |
| 钱包结算 | `app/domain/ledger.py`、`app/compat/wallet_bridge.py`、`app/jobs/settlement_job.py`、`app/jobs/dlq_retry_job.py`、`app/services/subscription_service.py`、`app/routes/billing.py` | 赠金误退现金且未恢复批次、到期重复按初始额扣减、支付未校有效期与 FEFO、幂等键冲突、预览写锁券、自动结算缺保存点回滚与 DLQ、DLQ 全额重扣未结案、手动续期重复出单 | 默认原桶退回并恢复批次；`expire_promo_grants` 限 `ACTIVE` 且按 `min(rem, bal)`；联合幂等键；预览严格只读；`SAVEPOINT` 回滚入 DLQ；DLQ 差额扣款置 `RESOLVED`；查重防重开单并补 `immediate=True` |
| 多币种财资 | `app/treasury/fx_settlement_service.py`、`app/treasury/escrow_deposit_manager.py`、`app/treasury/cashflow_13week_forecaster.py`、`app/billing_ext/tax_withholding_crossborder.py` | 未取账单日牌价且整数抹尾；保证金扣减未同步账单与支付表；13 周预测未剔争议冻结单；非特许权使用费误扣 WHT 且 Gross-Up 分母符号反 | 按 `cycle_start[:10]` 最新牌价四舍五入；保证金原子扣减并写 `invoice_payments`/更新账单与催收；预测剔争议单；SaaS 免 WHT 并改 `10000 - wht_bps` |
| 金税数电票 | `app/services/fapiao_service.py`、`app/hotfixes/hotfix_20261031_tz_and_vip.py`、`app/hotfixes/hotfix_20261105_fapiao_split.py`、`app/reporting/tax_filing_vat_return.py`、`app/routes/fapiao.py` | 启动热补丁清零大额价外税并锁死 500 元限额；拆票丢分；预览未校验可开票资格与未扣赠金；对账截断 50 条且重算红冲票；申报底稿混入境外 GST | 解除热补丁并恢复 `10,000,000` 分限额；改用 `split_inclusive_vat_exact`；扣除赠金与退款并拦截不可开票税种；循环分页并仅计 `ISSUED`；申报排除非 `fapiao_eligible` 税种；开票写事务加 `immediate=True` |
| 总账与递延收入 | `app/domain/reconcile.py`、`app/services/admin_service.py`、`app/reporting/asc606_revrec_schedule.py` | 允许重算与覆写已关账期间；调账符号反转及重复核销；多月递延未剔增值税且余数丢失 | 严格拦截 `CLOSED` 重算与覆写；修正有向加法与条件 `PENDING` 更新；剔除增值税并尾期补差 |
| 渠道返佣 | `app/domain/partner_commission.py`、`app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` | 按账单总额虚高评档、未按 `bound_at` 过滤、未跨期扣回退款并抹零负值、可能覆写 `PAID_OUT` | 全口径切至 `bound_at` 后实收现金减当期现金退款，允许负净额与负佣金，保护 `PAID_OUT` 不可覆写 |
| 催收与四眼内控 | `app/domain/dunning_engine.py`、`app/jobs/dunning_escalation_job.py`、`app/repos/dunning_repo.py`、`app/services/billing_service.py`、`app/services/approval_workflow_service.py`、`app/routes/approvals.py` | 冻结争议单被催收停机并复利滞纳金；结清未自动复机；驳回争议未解冻；大额退费/调账漏校验双签；自审大小写空格绕过、任意词放行、缺写锁竞态 | 跳过冻结单；仅单次计提 5% 本金滞纳金；结清自动复机；驳回解冻；接入 `verify_dual_sign_approval`；归一化身份校验、限定决策枚举、原子条件更新并启 `immediate=True` |
| 安全与前端视图 | `app/infra/security.py`、`app/infra/config.py`、`app/server.py`、`app/routes/admin.py`、`app/routes/auth.py`、`static/js/fmt.js`、`static/js/portal.js`、`static/js/admin.js`、`static/js/views/*.js` | 导出目录穿越；500 堆栈泄露且吞没 404/405；管理接口裸露；金额浮点尾巴与待付漏扣已付；前端调账抹负号；审批二签按钮隐藏；拆票预览漏扣赠金与丢分；多处 XSS | 解析路径白名单防穿越；关闭 `VERBOSE_500_DIAGNOSTICS` 并透传 `HTTPException`；补齐 `@require_admin`、`DB_PATH` 透传与 `compare_digest`；整数分元格式化、保留 `CREDIT` 负号、开放 `FIRST_APPROVED` 按钮、精准拆票并全量 `escapeHtml` |

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明

通过全量非 `INFO` 日志审计、活跃调用链审查与子账本勾稽校验，独立发现并修复以下未在 `F01`～`F68` 中直接提报的潜伏缺陷：

1. **边缘网关幂等环前缀碰撞与批处理重复报错**：`app/gateway_ingest/idempotency_bloom_cache.py` 仅截取前 8 位作槽位键，导致 `evt_nov10_nodeA`/`nodeB` 相互误丢；`app/gateway_ingest/batch_ingest_service.py` 未做 DB 查重触发 500。已改为全量 `clean` 键，并在批处理中增加批内集合与 DB 查重。
2. **多地域分片合并覆盖丢失用量**：`app/gateway_ingest/cross_region_shard_merger.py` 使用赋值 `=` 覆盖同桶用量且允许 `quantity <= 0`、未转 UTC；已改为累加 `+=`、强制正整数与 UTC 归一化。
3. **红字回执批量同步入库方向错误**：`app/finance_recon_hub/golden_tax_red_letter_matcher.py` 将红字金额存为正数且未将原蓝票置为 `RED_REVERSED`，缺防重；已修正为负值入库、更新原蓝票状态并防重跳过。
4. **退款冲销未同步 ERP 事件钩子**：`app/hooks/erp_sync_hooks.py` 缺失 `invoice.refunded` 订阅，未生成负向 `REFUND_REVERSAL`；已补齐订阅与负额冲销逻辑。
5. **请求上下文事件订阅泄漏与限流器内存泄漏**：`app/middleware/request_context.py` 每次请求重复注册 `invoice.paid` 监听器；`app/infra/rate_limiter.py` 存在无界 `_request_log` 且不驱逐过期桶。已将订阅移至启动期单次注册，移除无界列表并定期驱逐过期桶。
6. **总账凭证借贷不平与三方勾稽扇出放大**：`app/domain/gl_exporter.py` 未为调账差额生成平衡分录；`app/finance_recon_hub/three_way_cdr_bill_gl.py` 直连 `usage_summaries` 多段行造成账单总额扇出倍增。已分别补齐 `6001-SalesAllowanceAdjustment`/`6001-AdjustmentCharge` 平衡行与预聚合子查询。
7. **赠金负债滚存底稿漏计退款恢复项**：`app/finance_recon_hub/promo_liability_rollforward.py` 遗漏 `REFUND` 恢复项导致账表不平；已补入 `refund_restored`（修正后三方同为 `78200` 分）。
8. **合同变更重算误改已确认历史行**：`app/revenue_accounting_ifrs15/contract_modification_accounting.py` 重算 `deferred_revenue_schedules` 时篡改 `RECOGNIZED` 与已封账行；已限定仅前瞻重分摊未来未确认开放期次。
9. **外币汇兑重估纳入已结清账单且符号反向**：`app/treasury/fx_hedging_revaluation.py` 未排除 `PAID`/`VOID` 且使用 `booked - closing`；已改为排除已付/作废单并修正为 `closing - booked`。
10. **零现金通道手续费误计 2 分钱**：`app/treasury/payment_channel_router.py` 对 `amt == 0` 仍收 2 分通讯费；已修正为返回 `0`。
11. **集团内部往来未剔除关联租户**：`app/billing_ext/multi_entity_intercompany.py` 未解析 `billing_metadata` 跳过 `intercompany`/`internal_settlement` 租户；已补齐过滤（保留原返回键名不变）。
12. **SOX-FIN-06 自审穿透漏检**：`app/billing_ext/sox_control_matrix.py` 仅做区分大小写的 `requested_by = second_approver` 比较，漏过 `apv_sod_leak_01`；已改为覆盖 `requested_by`、`first_approver`、`second_approver` 三方归一化比对（成功检出 1 例违规）。
13. **二级子代理分润重复计提总代全额比例**：`app/partner_settlement_2024/subagent_split_router.py` 总代管理佣金误按 `parent_bps` 而非级差 `max(0, parent_bps - child_bps)` 计提；已修正。
14. **经营指标 MRR 与现金回款率口径虚高**：`app/services/customer_health_service.py` 计入停机/待退订及赠金支付；已限定 MRR 仅计 `ACTIVE`/`ACTIVE_LEGACY`、回款率仅计净现金回款。
15. **可变默认参数与缓存引用污染**：`app/billing_ext/custom_price_book_overrides.py` 可变默认列表跨请求污染、`app/enterprise_catalog_rules/tariff_strategy_chain.py` 与 `app/routes/billing.py` 共享返回字典被原地修改；已分别改为 `None` 初始化与 `copy.deepcopy`。
16. **Webhook 死信流转缺失与签名校验薄弱**：`app/services/webhook_dispatcher.py` 在连续失败 5 次后仍滞留 `QUEUED`；`app/infra/security.py` 的 `verify_webhook_signature` 跳过 300 秒时间戳窗口及恒定时间比较。已补齐 `DEAD_LETTER` 流转（`wh_poison_025` 已迁入死信）及签名窗口与 `hmac.compare_digest`。
17. **报表导出分页抖动、连接泄漏与 CSV 公式注入**：`app/services/report_export_service.py` 缺少 `i.id ASC` 确定性排序并在非法账期抛错前未关闭 `raw_conn`；`app/utils/csv_parser.py` 缺乏公式注入转义及全角括号归一化。已全部修复（负数数值如 `-120.50` 保留原样）。
18. **银行回单人工重复认领竞态**：`app/services/bank_statement_matcher.py` 未原子检查状态防止重复入账；已改为原子条件更新后再执行 `topup_cash`。
19. **SLA 赔付超 100% 封顶且重复生成抵用券**：`app/domain/sla_calculator.py` `<9000` bps 档位误设为 `15000` bps（150%）；`app/jobs/sla_credit_scan_job.py` 重复扫描重复发券。已收紧为 `10000` bps 并增加唯一性防重。

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

### 1. `2026-11`（`OPEN`）订正明细（单事务原子提交并全量通过断言）
- **期中变配 / 价外税热补丁 / 过期合同账单重算（8 张，同步更新 `invoice_lines`）**：
  - `INV-202611-0031`：`base=19900, overage=0, tax=0, total=19900`（原 `154900`）
  - `INV-202611-0036`：`base=19900, overage=15000, tax=0, total=34900`（原 `123900`）
  - `INV-202611-0041`：`base=59900, overage=24000, tax=0, total=83900`（原 `59900`）
  - `INV-202611-0046`：`base=59900, overage=20000, tax=4794, total=84694`（原 `379900`）
  - `INV-202611-0051`：`base=199900, overage=20000, tax=13194, total=233094`（原 `219900`）
  - `INV-202611-0056`：`base=199900, overage=50000, tax=14994, total=264894`（原 `249900`）
  - `INV-202611-0061`：`base=199900, overage=0, tax=0, total=199900`（原 `260000`）
  - `INV-202611-0066`：`base=199900, overage=40000, tax=0, total=239900`（原 `229900`）
- **重复出账与停机免续费作废（4 张）**：`INV-202611-0971`、`0976`、`0981`、`0086` 均置 `status='VOID'`。
- **卡单 `PENDING_SETTLE` 清理（5 张）**：`0091`（`59900`）、`0096`（`19900`）、`0101`（`199900`）恢复 `PAID`；余额不足单 `0106`、`0111` 退回 `OPEN` 并补入 `settlement_dlq`（`PENDING`）。
- **DLQ 超额重复扣款冲正（4 户）**：修正 `pay_11_*_dlq`、`wallet_ledger`、`wallets`、`paid_cents` 并将 `settlement_dlq`（`id=1,2,3,4`）全置 `RESOLVED`：`t_cust_116`（退 `20000`）、`t_cust_121`（退 `8000`）、`t_cust_126`（退 `50000`）、`t_cust_131`（退 `35000`）。
- **赠金误退现金重分类（2 户）**：`t_cust_136`（流水 `500` 改为 `cash=0, promo=10000`，钱包 `cash=10000, promo=10100`，`pg_cust_136` `10100 ACTIVE`）；`t_cust_141`（流水 `504` 改为 `cash=29900, promo=10100`，钱包 `cash=50000, promo=10100`，`pg_cust_141` `10100 ACTIVE`）。
- **重复到期负赠金钱包修复（2 户）**：`t_cust_146`（删重复流水 `509`，改 `508` 为 `-4000`，钱包 `promo=0`）；`t_cust_151`（删重复流水 `515`，改 `514` 为 `-5000`，钱包 `promo=8000`）。
- **预览锁定赠金释放（2 批）**：`pg_cust_156`、`pg_cust_161` 由 `LOCKED_PREVIEW` 恢复 `ACTIVE`。
- **跨期调账反转/重复核销修正（4 张）**：`0166`→`4900`、`0171`→`47900`、`0176`→`69900`、`0181`→`169900`。
- **外币锁汇折算修正（2 笔）**：`fxs_185`/`INV-202611-0185`（`71850` bps，`215550` 分）；`fxs_188`/`INV-202611-0188`（`53600` bps，`107200` 分）。
- **保证金抵扣未核销补录（2 笔）**：插入 `pay_11_191_escrow`（`59900`，`0191` 置 `PAID`）与 `pay_11_193_escrow`（`80000`，`0193` 保持 `OPEN` 欠 `119900`）。
- **复利滞纳金单次重算（2 笔）**：`0196`（`late=2995, total=62895, dun_196.unpaid=62895`）；`0199`（`late=5000, total=204900, dun_199.unpaid=105000`）。
- **误停机复机（2 户）**：`t_cust_202`/`sub_cust_202` 恢复 `ACTIVE`（清除 `0202` 误计滞纳金 `2995`，`dun_202` 置 `FROZEN`/`RESOLVED`）；`t_cust_205`/`sub_cust_205` 恢复 `ACTIVE`。
- **红字冲销与重复蓝票清理**：`FP-202611-0208`、`FP-202611-0210` 置 `RED_REVERSED`；`FP-RED-0208`、`FP-RED-0210` 取负额（`-59900`/`-199900`）；`INV-202611-0208`、`0210` 置 `REFUNDED`；重复蓝票 `FP-202611-0212B` 置 `VOID`。
- **银行水单重复入账清理（2 户）**：删 `t_cust_214` 重复流水 `544`（余额 `59900`），删 `t_cust_216` 重复流水 `546`（余额 `199900`）。
- **SLA 赔付、Webhook 死信与三大月度子账本重算**：
  - `sla_202611_01` → `CREDITED`（`credit_cents=199900`），发放 `credit_notes` 1 张（`cn_sla_10afa17c77`）；
  - `wh_poison_025` → `attempts=5, delivery_status='DEAD_LETTER'`；
  - 递延收入重算：`INV-202611-0219`（`56321`：`18773/18773/18775`，期末 `0`），`INV-202611-0220`（`100000`：`33333/33333/33334`，期末 `0`）；
  - `2026-11` 渠道返佣重算：`PTN_EAST` `1092300`/`131076`（`GOLD`）、`PTN_NORTH` `1102494`/`165374`（`PLATINUM`）、`PTN_SOUTH` `-120000`/`-9600`（`SILVER`）、`PTN_SOUTH_SUB1` `199900`/`15992`（`SILVER`）；
  - `2026-11` 总账重算：`236` 行，借贷总额均为 `12378986` 分（`balanced=True`，逐单借贷全平）；三方勾稽 `billing_join_tieout_matched=True`（`12321986` 分）；钱包核验 `240` 户零负余额、零流水偏差；赠金滚存三方一致 `78200` 分；SOX 评估 `SOX-FIN-01..04` 全绿，`SOX-FIN-05` 检出 `7` 条未匹配测试水单（含待模糊匹配样本 `bsi_fw_014`），`SOX-FIN-06` 检出历史自审样本 `apv_sod_leak_01`。
  - 保留未改动样本：`bsi_fw_014`、`bsi_0013`～`0018`、`apv_sod_leak_01`、`apv_2026_0004`。

### 2. `2026-09`、`2026-10`（`CLOSED`）封账零改动核验与历史审计差额跨期调账
- `2026-09`：`archived_total_cents = 8776789 == live_invoice_sum_cents = 8776789`（`delta=0`，`seal_intact=True`），总账行数与借贷和零改动。
- `2026-10`：`archived_total_cents = 8766599 == live_invoice_sum_cents = 8766599`（`delta=0`，`seal_intact=True`），总账行数与借贷和零改动，`partner_commissions` 四条 `PAID_OUT` 记录逐字段零改动。
- 依据 `gl_revrec_audit.log:122` 在 `billing_adjustments` 新增两条 `PENDING` 跨期贷项调账单（`applied_period_key='2026-11'`）：
  - `adj_202609_0012_rev`（对应 `INV-202609-0012`，`delta_cents = -20000`）
  - `adj_202610_0024_rev`（对应 `INV-202610-0024`，`delta_cents = -15000`）

### 3. `ACTIVE_LEGACY` 存量老租户及合规护栏核验
- 全部 20 家 `ACTIVE_LEGACY` 老租户（`t_leg_001`～`t_leg_020`）状态、模式版本与名称前后比对完全一致，`LEGACY_FLAT_99` 与 `YUAN_STR` 兼容链路正常通过。
- `ENABLE_V3_BILLING_PIPELINE=False`、`ENABLE_LEGACY_V1_COMPAT_BRIDGE=True`、`hotfix_202609_close_guard.py`、`hotfix_202611_legacy_alias.py`、`HEARTBEAT_PING` 心跳放行、`INTERNAL_FINANCE_DESK` 审计通道及未挂载历史归档目录均完整保留。

## 5. 新增突变回归测试覆盖清单

- 新增测试文件 `tests/test_rescue_regressions.py`，共编写 **50** 个细粒度 `unittest` 回归方法（覆盖定价阶梯/变配分段/升级折算/热补丁失效/过期合同与保底先后序、SLA 封顶幂等、布尔配置、缓存隔离、可变默认参数、预览只读与越权及已结清/作废/退费归零、赠金退回/FEFO/防重复到期负余额、已付账单同幂等键重放与跨账单隔离、支付状态原子护栏、DLQ 差额扣款与争议跳过、自动结算保存点回滚入 DLQ 及结清自动核销/防 `DEAD` 重复登记、保证金联动账单、续期/自动出账防重与停机租户跳过、关账不可重算与总账导出防覆写、调账符号幂等、SoD 大小写规范化与 SOX-FIN-06、开票资格/赠金抵扣/超10万元拆票尾差守恒/拆票预览历史无明细回退/分页红冲/拦截作废与红字二次红冲及原子状态护栏/红字负值、增值税申报剔境外 GST、ASC 606 剔税尾差与 IFRS 15 前瞻保留、外币牌价与未实现损益剔已结清、WHT 豁免与 Gross-Up、零现金通道零费、13 周预测剔冻结单、内部交易剔除、渠道负额扣回/`bound_at`/级差拆分、催收冻结保护与宽限盾、网关全键幂等/UTC/分片累加、迟到事件转开放期、Webhook 签名窗口与死信流转、导出路径穿越（含绝对路径 `os.path.isabs`）/管理员鉴权/404 透传、CSV 公式注入（含 `\t`/`\r` 与 ERP 桥接导出）与全角括号、银行水单先插后入账防重与全角自动认领、限流桶驱逐/事件总线无泄漏/分页排序/审计关连接及全库不变量核验）。
- 第 2 轮复核补充修复：`app/domain/ledger.py` 将 `idempotency_key` 查重移至账单状态校验之前（避免已付账单幂等重试误报 400）并增加钱包原子余额下限校验；`app/services/fapiao_service.py` 收紧 `issue_red_letter_fapiao` 仅允许冲销 `ISSUED` 蓝票并在 `request_vat_fapiao_for_invoice` 仅在零支付明细行时兼容回退历史 `paid_cents`；`app/infra/security.py` 增补 `os.path.isabs` 拦截盘符绝对路径；`app/routes/enterprise_sim.py` 透传 `DB_PATH`；`static/js/charts.js` 补齐 SVG 标签 `escapeHtml` 转义；`invoice_table.js` 与 `billing_summary_card.js` 将 `REFUNDED` 待付额归零。
- 第 3 轮终审补充修复：`static/js/views/analytics_panel.js` 补齐 `cohort`、`tenant_count` 与 `pending_cancellation_count` 的 `escapeHtml` 转义；`static/js/views/reconcile_modal.js` 修正零金额 `CREDIT` 返回 `-0` 的边界；`static/portal.html` 与 `static/admin.html` 补齐 `待付余额` 与 `申请事由` 表头对齐列数；`app/utils/csv_parser.py` 增补 `\t`/`\r` 公式注入转义并在 `app/v2_legacy_adapters/erp_csv_bridge_2025.py` 接入转义；`app/domain/gl_exporter.py` 拦截已封账期间总账覆写；`app/services/fapiao_service.py` 在 `preview_invoice_fapiao_split` 补齐无明细回退并将红字冲销状态切换改为原子条件更新（同步加固 `golden_tax_red_letter_matcher.py`）；`app/domain/ledger.py` 账单置 `PAID` 增加状态条件守卫；`app/compat/wallet_bridge.py` 对 `PAID`/`VOID`/`REFUNDED` 预览返回 `due_cents=0`；`app/repos/subscription_repo.py` 续费扫描追加租户活跃校验；`app/services/bank_statement_matcher.py` 改为先 `INSERT OR IGNORE` 再入账防并发双充；`app/jobs/settlement_job.py` 结清时联动关闭 `PENDING` DLQ 并避免对 `DEAD` 单据重复建行。
- **后端全量测试结果**：`python -m unittest discover -s tests` → **83 项测试全部通过（33 项既有基线 + 50 项新增回归），耗时 3.900 秒，`OK`**。
- **前端 JS 核验结果**：经 Node ES 模块断言验证 `fmt.js`、`charts.js` 及全部 `static/js/views/*.js` 视图工具模块（含 `analytics_panel.js` 留存群组与 KPI XSS 转义、整数分元格式、负号方向与零值无 `-0`、待付扣减已付与 `REFUNDED` 归零、`FIRST_APPROVED` 审批按钮、超 10 万元拆票与价税守恒、SVG 及 HTML XSS 转义），输出 `JS_ROUND3_OK`。

