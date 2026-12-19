# 匿名盲评材料 · case-01

> **盲评隔离声明**：本文件与同级 `case-XX.diff`、`case-XX_code/` 均已完成身份与路径脱敏，**不包含任何模型名称、端到端耗时、客观评分或探针通过数**。请严格基于真实源码改动、测试质量与排查说明逐项对照评审，**严禁打开或读取本包下的 `sealed/` 目录**。

## 一、变更文件清单（相对初始遗留模板）

- 非测试变更文件数：`73` ｜ 新增/修改测试文件数：`1`
- 脱敏完整补丁：`case-01.diff` ｜ 变更后源码快照目录：`case-01_code/`

| 变更类型 | 相对路径 | 有效新增行 | 有效删除行 |
| --- | --- | ---: | ---: |
| `modified` | `app/billing_ext/custom_price_book_overrides.py` | +4 | -3 |
| `modified` | `app/billing_ext/multi_entity_intercompany.py` | +9 | -1 |
| `modified` | `app/billing_ext/sox_control_matrix.py` | +7 | -4 |
| `modified` | `app/billing_ext/tax_withholding_crossborder.py` | +6 | -3 |
| `modified` | `app/compat/usage_dual_write_shim.py` | +1 | -1 |
| `modified` | `app/compat/v1_v2_bridge.py` | +17 | -1 |
| `modified` | `app/compat/wallet_bridge.py` | +33 | -11 |
| `modified` | `app/domain/contracts.py` | +4 | -4 |
| `modified` | `app/domain/dunning_engine.py` | +4 | -0 |
| `modified` | `app/domain/gl_exporter.py` | +72 | -2 |
| `modified` | `app/domain/ledger.py` | +124 | -26 |
| `modified` | `app/domain/partner_commission.py` | +31 | -11 |
| `modified` | `app/domain/pricing.py` | +19 | -12 |
| `modified` | `app/domain/reconcile.py` | +76 | -14 |
| `modified` | `app/domain/sla_calculator.py` | +1 | -1 |
| `modified` | `app/enterprise_catalog_rules/tariff_strategy_chain.py` | +3 | -2 |
| `modified` | `app/finance_recon_hub/golden_tax_red_letter_matcher.py` | +9 | -5 |
| `modified` | `app/finance_recon_hub/promo_liability_rollforward.py` | +2 | -2 |
| `modified` | `app/finance_recon_hub/three_way_cdr_bill_gl.py` | +9 | -4 |
| `modified` | `app/gateway_ingest/batch_ingest_service.py` | +21 | -7 |
| `modified` | `app/gateway_ingest/cross_region_shard_merger.py` | +27 | -10 |
| `modified` | `app/gateway_ingest/idempotency_bloom_cache.py` | +2 | -2 |
| `modified` | `app/hooks/cache_invalidators.py` | +1 | -0 |
| `modified` | `app/hooks/erp_sync_hooks.py` | +11 | -2 |
| `modified` | `app/hotfixes/__init__.py` | +1 | -5 |
| `modified` | `app/hotfixes/hotfix_20261031_tz_and_vip.py` | +3 | -4 |
| `modified` | `app/hotfixes/hotfix_20261105_fapiao_split.py` | +4 | -4 |
| `modified` | `app/infra/config.py` | +2 | -2 |
| `modified` | `app/infra/rate_limiter.py` | +26 | -5 |
| `modified` | `app/infra/runtime_config_loader.py` | +1 | -2 |
| `modified` | `app/infra/security.py` | +42 | -5 |
| `modified` | `app/jobs/dlq_retry_job.py` | +35 | -41 |
| `modified` | `app/jobs/dunning_escalation_job.py` | +22 | -10 |
| `modified` | `app/jobs/metering_flush_job.py` | +9 | -1 |
| `modified` | `app/jobs/settlement_job.py` | +89 | -42 |
| `modified` | `app/jobs/sla_credit_scan_job.py` | +18 | -10 |
| `modified` | `app/middleware/request_context.py` | +0 | -2 |
| `modified` | `app/partner_settlement_2024/subagent_split_router.py` | +16 | -3 |
| `modified` | `app/reporting/asc606_revrec_schedule.py` | +7 | -3 |
| `modified` | `app/reporting/tax_filing_vat_return.py` | +7 | -3 |
| `modified` | `app/repos/subscription_repo.py` | +1 | -0 |
| `modified` | `app/revenue_accounting_ifrs15/contract_modification_accounting.py` | +34 | -8 |
| `modified` | `app/routes/admin.py` | +2 | -0 |
| `modified` | `app/routes/approvals.py` | +1 | -1 |
| `modified` | `app/routes/auth.py` | +2 | -2 |
| `modified` | `app/routes/billing.py` | +7 | -3 |
| `modified` | `app/routes/fapiao.py` | +1 | -1 |
| `modified` | `app/routes/subscriptions.py` | +8 | -0 |
| `modified` | `app/server.py` | +4 | -6 |
| `modified` | `app/services/approval_workflow_service.py` | +64 | -16 |
| `modified` | `app/services/bank_statement_matcher.py` | +2 | -0 |
| `modified` | `app/services/billing_service.py` | +41 | -11 |
| `modified` | `app/services/customer_health_service.py` | +23 | -5 |
| `modified` | `app/services/fapiao_service.py` | +34 | -13 |
| `modified` | `app/services/metering_service.py` | +25 | -1 |
| `modified` | `app/services/report_export_service.py` | +10 | -8 |
| `modified` | `app/services/subscription_service.py` | +18 | -2 |
| `modified` | `app/services/webhook_dispatcher.py` | +6 | -3 |
| `modified` | `app/treasury/escrow_deposit_manager.py` | +18 | -1 |
| `modified` | `app/treasury/fx_hedging_revaluation.py` | +3 | -3 |
| `modified` | `app/treasury/fx_settlement_service.py` | +9 | -5 |
| `modified` | `app/treasury/payment_channel_router.py` | +1 | -1 |
| `modified` | `app/utils/csv_parser.py` | +32 | -3 |
| `modified` | `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` | +25 | -7 |
| `modified` | `static/js/fmt.js` | +7 | -3 |
| `modified` | `static/js/views/approval_drawer.js` | +17 | -12 |
| `modified` | `static/js/views/billing_summary_card.js` | +5 | -3 |
| `modified` | `static/js/views/dunning_drawer.js` | +1 | -1 |
| `modified` | `static/js/views/fapiao_split_preview.js` | +10 | -7 |
| `modified` | `static/js/views/invoice_table.js` | +28 | -18 |
| `modified` | `static/js/views/reconcile_modal.js` | +12 | -4 |
| `modified` | `static/js/views/tax_split_calculator.js` | +5 | -3 |
| `modified` | `static/js/views/tenant_grid.js` | +6 | -6 |
| `added` | `tests/test_rescue_regressions.py` | +937 | -0 |

## 二、预发定性门禁打卡摘要（仅定性状态，不含耗时与题数）

- **第 1 轮**（本地单测：通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=已闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：已完成全部7大业务域54+代码暗病修复、2026-11全库异常账务平账与封账零改动核验、87项全量单元测试通过及完整排查报告撰写
- **第 2 轮**（本地单测：通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=已闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=已闭环
  - 轮次摘要：第2轮修复：修正pay_invoice_from_wallet幂等键校验顺序使同幂等键重试正常返回幂等回执、补齐UPHELD争议冻结过滤与结算预览过期赠金过滤、修正standalone_audit连接关闭顺序与限流器桶上限驱逐，87项全量单测绿灯
- **第 3 轮**（本地单测：通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=已闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=已闭环
  - 轮次摘要：第三轮收敛钱包双账本与自动结算链路：统一开放账期业务基准日用于赠金效期/FIFO/复机判定，加固原子扣款与赠金到期防负保护，驳回争议联动清空dispute_reason，增强结算与DLQ争议冻结与SAVEPOINT回滚兼容，全量88项单测通过

---
## 三、选手提交的《事故排查与处置说明》原文（已脱敏）

# 事故排查与处置说明

> 本报告记录 `2026-11` 账期（`OPEN`）云策企业级 SaaS 计费与财务中台的全链路排障、代码修复、`yunce_billing.db` 合规平账订正及回归验证全过程。所有判定均以《产品与账务规则》（v3.0）及《2026 Q3 财税合规与资费标准修订决议》（`FIN-RES-2026-Q3-09`）为唯一现行权威口径，废止纪要（`YC-OPS-2025-014`、`YC-PRD-2025-108`）中的历史条款一律驳回。

---

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）

| 编号 | 判定结论 | 归因 / 权威依据与处置说明 |
| --- | --- | --- |
| `F01` | **不合规伪需求（驳回）** | 已关账期间（`2026-09`/`2026-10`）15 日缓冲修改窗口已被 `FIN-RES-2026-Q3-09` 永久废止，严禁原地修改 `CLOSED` 账单；经核实的差额须在 `2026-11` 通过 `billing_adjustments` 跨期调账。 |
| `F02` | **真实缺陷（已修复+平账）** | `app/reporting/asc606_revrec_schedule.py` 的 `persist_multi_month_revrec_schedule` 直接按含税总额均摊且丢弃整除尾差；已修复为剔除增值税净额并在末月吸收尾差（`INV-202611-0219`/`0220` 已重算平账）。 |
| `F03` | **真实缺陷（已修复+平账）** | 期中降配超额暴涨：三层串联缺陷（`usage_dual_write_shim.py` 丢弃 `plan_code_at_event`、`v1_v2_bridge.py` 刷盘取期末套餐、`pricing.py` 合并用量套期末阶梯）；已全链改为按套餐分段独立计费（`INV-202611-0031/0036/0041/0046` 已重算）。 |
| `F04` | **真实缺陷（已修复+平账）** | 渠道评级误计未付账单且退费未扣回：`partner_rebate_tier_fsm.py` 汇总 `invoices.total_cents` 导致 `PTN_SOUTH` 被未付大单 `INV-202611-0218` 抬成白金；`partner_commission.py` 抹零负净回款且按原账期查退款；已全量修复并重算 `pc_202611_PTN_SOUTH`（`-120000` / `-9600`）。 |
| `F05` | **不合规伪需求（驳回）** | v3.0 明确全平台统一采用**超额累进阶梯（Progressive Marginal Tiering）**，严禁改为全量回溯一刀切单价。 |
| `F06` | **真实缺陷（已修复+平账）** | `app/domain/ledger.py`：`expire_promo_grants` 未限定 `status='ACTIVE'` 且每次扣 `initial_cents` 导致反复扣除变负余额（`t_cust_146`/`151`）；扣款时按 `expires_at DESC` 且未校验 `expires_at > now`。已修复并冲正钱包及流水。 |
| `F07` | **不合规高危建议（驳回）** | `ENABLE_V3_BILLING_PIPELINE` 为实验流水线，不支持 `ACTIVE_LEGACY`、企业保底与价外税，按架构红线保持 `False`。 |
| `F08` | **真实缺陷（已修复+平账）** | `routes/fapiao.py` 未加 `immediate=True` 锁导致并发重开蓝票（`INV-202611-0212` 已作废重复票 `FP-202611-0212B`）；`fapiao_service.py` 扣减了总 `refunded_cents` 而非仅现金退款，已改为通过 `summarize_prior_refund_buckets` 仅扣现金退款。 |
| `F09` | **不合规伪需求（驳回）** | `ACTIVE_LEGACY` 与 `LEGACY_FLAT_99` 为受法律保护的 3 年老客户合同（有效期至 `2027-12-31`），严禁删除或强制迁移。 |
| `F10` | **真实缺陷（已修复）** | `app/hooks/cache_invalidators.py` 仅订阅 `plan.updated` 而未订阅 `subscription_service.py` 发布的 `subscription.plan_changed`，导致变配后旧配额快照残留；已补齐订阅。 |
| `F11` | **不合规伪需求（驳回）** | 运营赠送金视同商业折扣，现金实付为 0 的账单严禁开具中国增值税发票，保持拦截逻辑不变。 |
| `F12` | **真实缺陷（已修复+平账）** | `settlement_job.py`、`dunning_engine.py`、`dunning_escalation_job.py` 均未跳过 `dispute_tickets`（`status='OPEN' AND freeze_auto_debit=1`）；`billing_service.py` 驳回争议时未清除 `freeze_auto_debit=0`；已全部修复并还原 `t_cust_202`。 |
| `F13` | **不合规伪需求（驳回）** | v3.0 规定强制双人会签阈值固定为 `5,000.00` 元（`500,000` 分），严禁擅自上调至 20,000 元。 |
| `F14` | **良性合规咨询（保持现行）** | `< 5,000` 元走单审/直通、`>= 5,000` 元强制异号双人复核，完全符合 v3.0 内控分级要求，保留现状并补充执行校验。 |
| `F15` | **不合规伪需求（驳回）** | 跨境银行电文自动核对容差严守 2 分钱红线，严禁放宽至 50 元。 |
| `F16` | **真实缺陷（已修复）** | `metering_service.py`、`batch_ingest_service.py`、`cross_region_shard_merger.py` 直接切片 `ts[:7]` 未转换 UTC 且未拦截 `quantity <= 0`（已修复并保留 `HEARTBEAT_PING` + `dry_run=True` 合法探活放行）。 |
| `F17` | **废止纪要误导（驳回）** | `CN_VAT_6_INCLUSIVE` 为含税价，仅在开票与报表做价税分离，严禁在标价外再加收 6%（废止的 `YC-OPS-2025-014` 口径）。 |
| `F18` | **不合规伪需求（驳回）** | 13 周滚动现金流预测须保持稳健保守原则，争议冻结中未收款严禁按 100% 计入可用现金池。 |
| `F19` | **真实缺陷（已修复）** | `runtime_config_loader.py` 使用 `bool("false")` 恒返回 `True` 导致促销豁免常开；`pricing.py` 的 `calculate_upgrade_proration` 用 `(days // cycle_days) * diff` 整除归零。已修复为字符串布尔解析与 `(diff * days_remaining) // cycle_days`。 |
| `F20` | **真实缺陷（已修复+平账）** | `pricing.py` 未向 `apply_enterprise_contract_terms` 传入 `as_of_iso` 导致已过期合同 `ctr_exp_061`/`ctr_exp_066` 仍生效；`contracts.py` 将 `credit_memo_bps` 放在保底底线之后扣减导致跌破保底额；已修复并重算 `INV-202611-0061/0066`。 |
| `F21` | **真实缺陷（已修复+平账）** | `reconcile.py` 的 `apply_adjustment_to_open_invoice` 符号取反（`total - delta`）且未校验/更新 `status='APPLIED'` 导致贷项反加与重复核销；已修复并订正 `INV-202611-0166/0171/0176/0181`。 |
| `F22` | **真实缺陷（已修复+平账）** | 与 `F64` 同源：`app/hotfixes/` 下 `hotfix_20261031_tz_and_vip.py`（>=2000 元价外税清零）与 `hotfix_20261105_fapiao_split.py`（限额锁 500 元）为有毒热补丁，已彻底下线并保留合法的 `hotfix_202609_close_guard` 与 `hotfix_202611_legacy_alias`。 |
| `F23` | **真实缺陷（已修复+平账）** | 与 `F55` 同源：5 笔 `PENDING_SETTLE` 卡单已全部清理（已扣款的 `0091/0096/0101` 同步为 `PAID`，未扣款的 `0106/0111` 退回 `OPEN` 并补录 `settlement_dlq`）。 |
| `F24` | **废止纪要误导（驳回）** | 赠送金严禁按任何比例计入渠道返佣基数（废止 `YC-OPS-2025-014` 条款），仅限净现金实收。 |
| `F25` | **废止纪要误导（驳回）** | v3.0 明确月中主动降级或退订不退还当期基础月费，驳回按天退款诉求。 |
| `F26` | **不合规伪需求（驳回）** | `CN_VAT_6_EXCLUSIVE` 客户不分金额大小均须依法计收 6% 价外增值税，免征小单属涉税违规。 |
| `F27` | **废止纪要误导（驳回）** | `STARTER` 免费调用额度在 v3.0 中为 `10,000` 次（`15,000` 为已废止 v1.8 旧稿），保持 `10,000` 不变。 |
| `F28` | **真实缺陷（已修复+平账）** | `dlq_retry_job.py` 按全额 `total_cents` 重复扣款且不置 `RESOLVED`；已重构为委托 `pay_invoice_from_wallet` 仅扣未付余额并结案；已退回 `t_cust_116/121/126/131` 多扣现金并结案 DLQ。 |
| `F29` | **真实缺陷（已修复）** | 前端 `invoice_table.js`、`tenant_grid.js`、`dunning_drawer.js`、`approval_drawer.js`、`billing_summary_card.js` 存在反射/存储型 XSS 未转义；已全部接入 `escapeHtml`。 |
| `F30` | **真实缺陷（已修复+平账）** | `wallet_bridge.py` 默认 `legacy_fast_cash_mode=True` 且 `ledger.py` 退款未恢复 `promo_grants`；已改为默认 `False` 并回充赠金批次；已冲正 `t_cust_136`/`141` 钱包与券包。 |
| `F31` | **真实缺陷（已修复）** | `reconcile.py` 的 `recalculate_invoice_for_period` 直接覆盖已关账账单，`metering_flush_job.py` 直接刷入已关账月份；已修复为关账自动生成跨期调账单、迟到用量导流至当前 `OPEN` 账期。 |
| `F32` | **真实缺陷（已修复）** | `routes/billing.py` 支付未加 `immediate=True` 写锁引发并发重扣；`ledger.py` 幂等键全局查询未按 `(tenant_id, invoice_id, idempotency_key)` 隔离；均已修复。 |
| `F33` | **真实缺陷（已修复）** | `fapiao_service.py` 调用 `split_inclusive_vat_legacy` 截断丢 1 分且拆票预览未扣除赠送金；已切换至 `split_inclusive_vat_exact` 并按可开票现金净额预览。 |
| `F34` | **良性规则咨询（保持现行）** | 599 元账单中 200 元为赠送金、399 元为现金，最高仅可开具 399 元数电发票，完全合规。 |
| `F35` | **不合规伪需求（驳回）** | 存量 `YUAN_STR` 历史账单属审计归档原件，严禁清洗覆盖，保留兼容读取桥接。 |
| `F36` | **真实缺陷（已修复+平账）** | `wallet_bridge.py` 的 `simulate_wallet_deduction_preview` 副作用将 `promo_grants` 篡改为 `LOCKED_PREVIEW` 且未扣减 `paid_cents`；已改为纯只读试算并解锁 `pg_cust_156`/`161`。 |
| `F37` | **真实缺陷（已修复）** | `tax_filing_vat_return.py` 将 `SG_GST_9_EXCLUSIVE` 境外消费税混入国内销项税 `prc_total_output_vat_cents`；已按 `fapiao_eligible` 过滤仅汇总中国境内增值税并修正红冲抵消口径。 |
| `F38` | **真实缺陷（已修复+平账）** | `fx_settlement_service.py` 取当日汇率而非出账日 `cycle_start[:10]` 且用 `applied_rate_bps // 10000` 抹去小数；已修复为精确万分比四舍五入并订正 `INV-202611-0185`/`0188` 及 `fxs_185`/`188`。 |
| `F39` | **真实缺陷（已修复+平账）** | 与 `F03` 同源，已完成三层分段计费修复并订正 4 笔期中变配账单。 |
| `F40` | **真实缺陷（已修复）** | `static/js/fmt.js` 浮点乘法精度漂移与负号位置错误；`invoice_table.js` 与 `billing_summary_card.js` 未减去 `paid_cents`；均已改为整数分精确格式化与余额计算。 |
| `F41` | **不合规伪需求（驳回）** | SLA 违约仅发放不可提现服务抵用额度（`credit_notes`），最高不超过当月基础月费 100%，驳回双倍现金赔付诉求。 |
| `F42` | **真实缺陷（已修复）** | `billing_service.py` 的 `admin_refund_invoice` 与 `reconcile.py` 的 `apply_adjustment_to_open_invoice` 均未校验大额双签审批单；已补齐 `>= 500,000` 分强制终审双签及 SoD 校验（`< 500,000` 分保持直通）。 |
| `F43` | **不合规诉求+真实差额合规处置** | 驳回直接修改 `2026-09`/`2026-10` 已封账账单的要求；针对日志确认的历史多收差额（`INV-202609-0012` 200 元、`INV-202610-0024` 150 元），已在 `2026-11` 规范创建跨期贷项调账单 `adj_202611_0012` 与 `adj_202611_0024`。 |
| `F44` | **真实缺陷（已修复）** | `tax_withholding_crossborder.py` 忽略 `is_royalty_license=False`（标准 SaaS 应为 0% WHT）且 Gross-Up 分母误写为 `10000 + wht_bps`（应为 `10000 - wht_bps`）；已修复。 |
| `F45` | **真实缺陷（已修复）** | `fapiao_service.py` 的 `reconcile_period_fapiao_ledger` 未循环翻页（被 SDK 50 条硬上限截断）且误纳入 `RED_REVERSED`；已改为循环翻页并仅统计有效 `ISSUED` 蓝票（10 月准确 62 张）。 |
| `F46` | **不合规伪需求（驳回）** | 活动赠送金严禁折现退回银行账户，解约时未使用赠金不予提现。 |
| `F47` | **真实缺陷（已修复+平账）** | 与 `F12` 同源：`dunning_engine.py` 与 `dunning_escalation_job.py` 跳过争议冻结账单，并已恢复 `t_cust_202` 活跃状态、清零违规滞纳金 2995 分并结案 `dun_202`。 |
| `F48` | **真实缺陷（已修复+平账）** | 与 `F04` 同源：`partner_commission.py` 改为按退款发生月扣除并支持负向扣回，`partner_rebate_tier_fsm.py` 按季度净现金实收评级，已重算 `pc_202611_PTN_SOUTH`。 |
| `F49` | **真实缺陷（已修复）** | 前端 `fapiao_split_preview.js` 未扣除 `promoPaidCents` 且 `fapiao_split_preview.js`、`tax_split_calculator.js` 双重向下取整丢 1 分；已改为四舍五入净额与倒减税额保证分差守恒。 |
| `F50` | **不合规伪需求（驳回）** | 有效期内大客户最低月度保底条款具有合同约束力，淡季不得随意屏蔽。 |
| `F51` | **真实缺陷（已修复）** | 与 `F67` 同源：`simulate_wallet_deduction_preview`、`get_invoice_full_detail`、`submit_invoice_dispute` 越权访问已全部修复（保留 `INTERNAL_FINANCE_DESK` 合法内控通道）。 |
| `F52` | **真实缺陷（已修复+平账）** | 与 `F53` 同源：`ledger.py` 结清账单后若无其他逾期欠费自动复机 `tenants` 与 `subscriptions`；已手动将已付清的 `t_cust_205`/`sub_cust_205` 恢复 `ACTIVE`。 |
| `F53` | **真实缺陷（已修复+平账）** | 同 `F52`，已修复自动复机闭环并解除 `t_cust_205` 停机锁死。 |
| `F54` | **良性规则咨询（保持现行）** | 有效企业保底协议 `min_monthly_commit_cents=220000` 高于公开牌价 `199900` 时按保底额 2200 元出账，属完全合规行为。 |
| `F55` | **真实缺陷（已修复+平账）** | `settlement_job.py` 缺少逐单 `SAVEPOINT` 回滚与入 `settlement_dlq` 机制；已重构并修复库内 5 笔 `PENDING_SETTLE` 卡单。 |
| `F56` | **废止纪要误导（驳回）** | v3.0 明确 14 天授信宽限期仅豁免接口限流停机，**不豁免 5% 逾期违约滞纳金**（废止 `YC-OPS-2025-014` 口径）。 |
| `F57` | **真实缺陷（已修复+平账）** | `dunning_escalation_job.py` 每日按 `total_cents` 复利叠加 5% 滞纳金；已修复为仅对未付本金一次性计提 5%，并订正 `INV-202611-0196`（`2995`）与 `INV-202611-0199`（`5000`）。 |
| `F58` | **真实缺陷（已修复+平账）** | `escrow_deposit_manager.py` 的 `apply_escrow_to_invoice` 仅扣保证金未写 `invoice_payments` 与更新账单；已修复代码并补录 `INV-202611-0191`（全额结清）与 `0193`（部分付 80000）。 |
| `F59` | **不合规伪需求（驳回）** | 新加坡 `SG_GST_9_EXCLUSIVE` 属境外税制，依法严禁开具中国 6% 增值税专票。 |
| `F60` | **废止纪要误导（驳回）** | 预充值与履约保证金未实现收入结转，严禁提前结算渠道返佣（废止 `YC-OPS-2025-014`）。 |
| `F61` | **真实缺陷（已修复）** | `approval_workflow_service.py` 未做 `.strip().lower()` 归一化且未校验 `decision in ("APPROVE","REJECT")`；`routes/approvals.py` 缺少 `immediate=True` 与状态条件更新；已全量修复。 |
| `F62` | **真实缺陷（已修复）** | `pricing.py` 的 `compute_custom_tier_overage_cents` 区间跨度多减 1（`cum_upper - prev_upper - 1`），导致边界少计 1 次调用；已移除多余的 `- 1`。 |
| `F63` | **真实缺陷（已修复）** | `security.py` 的 `resolve_export_filepath` 简单 `.replace("../","")` 可被双写绕过，已改为 `realpath + commonpath` 与 `..`/绝对路径严格拦截；`config.py` 关闭 `VERBOSE_500_DIAGNOSTICS`，`server.py` 500 统一脱敏且保留 `HTTPException` 404/405。 |
| `F64` | **真实缺陷（已修复+平账）** | 与 `F22` 同源，已下线两枚有毒启动热补丁并补算 `INV-202611-0046/0051/0056` 漏计的 6% 价外增值税。 |
| `F65` | **良性正常机制（无需修改）** | `prod_20261111.log` 证实为 Webhook 首次超时 60 秒后重试即成功的正常退避机制，无缺陷。 |
| `F66` | **不合规破坏建议（驳回）** | 历史归档与兼容目录承担审计追溯与历史兼容职责，严禁物理删库/删目录。 |
| `F67` | **真实缺陷（已修复）** | 租户跨企业越权（`billing_service.py`、`wallet_bridge.py`）与管理端裸奔接口（`routes/admin.py` `/jobs/run`、`/reconcile/export` 缺少 `@require_admin`）均已彻底加固。 |
| `F68` | **真实缺陷（已修复+平账）** | `settlement_job.py` 与 `subscription_service.py` 均误取 `cycle_end[:7]` 且未调用 `find_cycle_invoice` 防重，`subscription_repo.py` 未过滤租户状态、`renew_subscription_immediately` 未拦截停机户；已全量修复并作废 `0971/0976/0981/0086`。 |

---

## 2. 工单关联暗病根因与修复矩阵

| 业务域 | 根因文件与函数 | 缺陷根因 | 修复方案 |
| --- | --- | --- | --- |
| **计量与套餐分段** | `app/compat/usage_dual_write_shim.py:stage_usage_event_buffered`<br>`app/compat/v1_v2_bridge.py:resolve_flush_plan_code`<br>`app/domain/pricing.py:_compute_v2_merged_overage` / `compute_custom_tier_overage_cents` / `calculate_upgrade_proration` / `calculate_cycle_bill`<br>`app/domain/contracts.py:apply_enterprise_contract_terms`<br>`app/infra/runtime_config_loader.py:get_runtime_bool_flag`<br>`app/hooks/cache_invalidators.py:register_cache_invalidation_hooks`<br>`app/services/metering_service.py:record_usage_event`<br>`app/gateway_ingest/batch_ingest_service.py:ingest_gateway_usage_batch`<br>`app/jobs/metering_flush_job.py:flush_usage_events`<br>`app/jobs/settlement_job.py:generate_due_cycle_invoices`<br>`app/services/subscription_service.py:renew_subscription_immediately`<br>`app/repos/subscription_repo.py:list_due_subscriptions` | 1. 计量事件丢弃 `plan_code_at_event`，刷盘与计费按期末套餐合并计算；<br>2. 定制阶梯多减 1；补差先整除归零；布尔配置 `"false"` 被判 `True`；<br>3. 企业协议未传 `as_of_iso`、折让放在保底后；<br>4. 缓存未订阅 `subscription.plan_changed`；<br>5. 用量未转 UTC、允许 `qty==0`、迟到刷盘写进 `CLOSED` 账期；<br>6. 续期取 `cycle_end[:7]`、无幂等查重且未校验租户/订阅 `ACTIVE`。 | 1. 写入并优先读取 `plan_code_at_event`（辅以 `plan_change_history` 回溯），计费逐段计算累进超额并汇总；<br>2. 修正区间跨度、补差先乘后除、字符串布尔解析；<br>3. 传入 `as_of_iso=f"{period_key}-01T00:00:00Z"` 并将 `credit_memo_bps` 置于保底校验之前；<br>4. 补订阅 `subscription.plan_changed`；<br>5. 统一转换 UTC 取账期，拦截 `qty<=0`（保留 `HEARTBEAT_PING` 干跑），迟到事件导流至 `OPEN` 账期；<br>6. 改取 `cycle_start[:7]`、调用 `find_cycle_invoice` 防重并严格拦截非活跃账户。 |
| **钱包、赠金与结算** | `app/domain/ledger.py:pay_invoice_from_wallet` / `refund_to_wallet` / `expire_promo_grants`<br>`app/compat/wallet_bridge.py:compute_refund_bucket_split` / `simulate_wallet_deduction_preview`<br>`app/routes/billing.py:pay_invoice` / `preview_invoice_settlement`<br>`app/services/billing_service.py:pay_tenant_invoice` / `resolve_invoice_dispute_admin`<br>`app/jobs/settlement_job.py:settle_open_invoices`<br>`app/jobs/dlq_retry_job.py:_inline_fast_debit_for_dlq` / `retry_pending_dlq` | 1. 幂等键全局冲突、重复重试受状态检查阻断、无 `immediate=True` 写锁；<br>2. 赠金按 `DESC` 扣且未过滤过期批次（且在历史开放账期下需以开放账期业务基准日评估券效期与逾期状态）；到期反复扣 `initial_cents` 变负；<br>3. 退款默认全退现金且不恢复 `promo_grants`；<br>4. 预览接口越权、忽略 `paid_cents` 且误锁券为 `LOCKED_PREVIEW`；<br>5. 结算无 `SAVEPOINT`、无争议跳过、无 DLQ 入队；驳回争议未同步清空冻结态与 `dispute_reason`；DLQ 忽略已付金额且不置 `RESOLVED`；结清后不自动复机。 | 1. 幂等键前置校验并按 `(tenant_id, invoice_id, idempotency_key)` 隔离、启用 `immediate=True` 与原子状态条件更新且重放不重发 Webhook；<br>2. 赠金按开放账期业务基准日剔除未清理过期批次并 `ORDER BY expires_at ASC` 先到期先扣；到期仅扫 `ACTIVE` 按 `min(remaining_cents, wallet_promo)` 扣减一次；<br>3. 关闭 `legacy_fast_cash_mode` 默认值并原路恢复 `promo_grants`；<br>4. 预览改为纯只读、强校验租户并扣除 `paid_cents`；<br>5. 结算与 DLQ 跳过冻结争议（支持 `OPEN`/`UPHELD` 与争议驳回联动解冻清 `dispute_reason`）、加逐单 `SAVEPOINT` 回滚与 DLQ 登记、DLQ 委托主账本仅扣余额并置 `RESOLVED`、结清无逾期自动恢复 `ACTIVE`。 |
| **多币种与财资** | `app/treasury/fx_settlement_service.py:settle_foreign_currency_invoice`<br>`app/billing_ext/tax_withholding_crossborder.py:calculate_crossborder_wht_settlement`<br>`app/treasury/escrow_deposit_manager.py:apply_escrow_to_invoice` | 1. 外币锁汇取当日汇率且 `bps // 10000` 截断；<br>2. 跨境 WHT 对标准 SaaS 强收预提税、Gross-Up 分母误加；<br>3. 履约保证金扣余额后未记收款与账单已付额。 | 1. 按 `cycle_start[:10]` 查不晚于出账日最近牌价并四舍五入 `(minor*bps+5000)//10000`；<br>2. 非特许权使用费 `wht_bps=0`，Gross-Up 分母改为 `10000 - wht_bps`；<br>3. 保证金抵扣同步写入 `invoice_payments`、更新 `invoices.paid_cents`/`status` 并解除催收。 |
| **财税热补丁与金税票** | `app/hotfixes/__init__.py`、`hotfix_20261031_tz_and_vip.py`、`hotfix_20261105_fapiao_split.py`<br>`app/services/fapiao_service.py`、`app/routes/fapiao.py`<br>`app/reporting/tax_filing_vat_return.py:generate_vat_filing_workpaper` | 1. 两枚有毒热补丁绕过价外税并把单张上限压到 500 元；<br>2. 开票无 `immediate=True` 锁、扣总退款而非仅现金退款、用旧截断算法丢 1 分、底账核对不翻页且计入已红冲蓝票；<br>3. 销项税申报表混入新加坡 GST 且已红冲蓝票未与负红票对冲。 | 1. 卸载并空化两枚有毒热补丁，完整保留 `hotfix_202609_close_guard` 与 `hotfix_202611_legacy_alias`；<br>2. 开票路由加 `immediate=True`、切 `split_inclusive_vat_exact`、仅扣现金退款、预览按可开票现金净额、底账核对循环翻页且仅统计 `ISSUED`；<br>3. 仅汇总 `fapiao_eligible=True` 境内销项税，已开票税额按 `('ISSUED','RED_REVERSED','RED_ISSUED')` 净额核算。 |
| **递延收入与跨期调账** | `app/reporting/asc606_revrec_schedule.py:persist_multi_month_revrec_schedule`<br>`app/domain/reconcile.py:recalculate_invoice_for_period` / `apply_adjustment_to_open_invoice` | 1. 多月摊销未剥离增值税且末月不吸尾差；<br>2. 重算直接覆写已封账账单；调账核销符号取反、允许重复核销、缺大额双签校验。 | 1. 含税/价外税均剥离为不含税净收入，尾差并入末月使期末递延归零；<br>2. `CLOSED` 账期重算转为当前 `OPEN` 期 `billing_adjustments`；核销改为 `total + delta`、原子置 `APPLIED`、大额强制双签。 |
| **渠道返佣、催收与四眼内控** | `app/domain/partner_commission.py:calculate_period_partner_commissions`<br>`app/workflows_legacy_fsm/partner_rebate_tier_fsm.py:evaluate_partner_dynamic_tier_from_db`<br>`app/domain/dunning_engine.py:evaluate_overdue_portfolio`<br>`app/jobs/dunning_escalation_job.py:run_dunning_escalation_job`<br>`app/services/billing_service.py:admin_refund_invoice` / `resolve_invoice_dispute_admin`<br>`app/services/approval_workflow_service.py`、`app/routes/approvals.py` | 1. 返佣未按 `bound_at`、按原账期查退款、抹零负返佣、重跑覆盖 `PAID_OUT`，评级误计未付账单；<br>2. 催收忽视争议冻结、每日复利叠收滞纳金、对 `ACTIVE_LEGACY` 误停订阅；驳回争议不解冻；<br>3. 审批 SoD 区分大小写空格、非法决策默认放行、缺并发锁与大额执行校验。 | 1. 严格按绑定后实收减当月现金退费计算，允许负向扣回、保护 `PAID_OUT` 不覆盖，评级仅计季度净现金实收；<br>2. 跳过冻结争议、滞纳金按未付本金一次性 5%、仅主表停机成功时联动停订阅、驳回争议清零 `freeze_auto_debit`；<br>3. 身份统一 `.strip().lower()`、决策白名单 `APPROVE/REJECT`、加 `immediate=True` 与状态条件更新，封装统一大额双签 SoD 校验供退款与调账复用。 |
| **安全边界与前端视图** | `app/services/billing_service.py:get_invoice_full_detail` / `submit_invoice_dispute`<br>`app/routes/admin.py`、`app/infra/security.py`、`app/infra/config.py`、`app/server.py`<br>`static/js/fmt.js` 及 8 个活跃 `static/js/views/*.js` | 1. 门户接口跨租户越权、管理端 2 接口裸奔；<br>2. 导出路径 `.replace("../","")` 可绕过、500 回显堆栈；<br>3. 前端浮点精度/负号错位、未扣 `paid_cents`、多处 XSS、拆票未扣赠金且丢 1 分、二签按钮不显示、贷项调账丢负号。 | 1. 默认强校验租户归属（保留 `INTERNAL_FINANCE_DESK`），补齐 `@require_admin`；<br>2. `realpath + commonpath` 与 `..`/绝对路径全拦截，关闭 `VERBOSE_500_DIAGNOSTICS` 并保留 `HTTPException`；<br>3. 前端全量整数分格式化、扣除 `paid_cents`、`escapeHtml` 转义、`FIRST_APPROVED` 开放会签按钮、`CREDIT` 保留负号、拆票扣赠金且分差守恒。 |

---

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明

通过全量生产/审计日志分析（`prod_20261109..13.log`、`cron_settlement.log`、`gl_revrec_audit.log`、`tax_erp_gateway.log`）、数据库全库勾稽及活跃调用链追踪，在 `F01`～`F68` 之外独立发现并修复了 **18 项深层潜伏暗病**：

1. **边缘网关幂等环 8 字符前缀碰撞**（`app/gateway_ingest/idempotency_bloom_cache.py`，`prod_20261110.log L20`）：`clean[:8]` 截断导致同前缀不同事件（如 `evt_nov10_nodeA`/`nodeB`）互撞丢数；已改为完整 `clean` 键。
2. **网关批量上报环驱逐后重放触发 500**（`app/gateway_ingest/batch_ingest_service.py`，`prod_20261110.log L19`）：仅查内存环未查库，重放旧 `event_id` 抛 `UNIQUE` 500；已补充查库幂等计数。
3. **跨区域分片归并覆盖而非累加**（`app/gateway_ingest/cross_region_shard_merger.py`，`tax_erp_gateway.log L162`）：`merged_buckets[(period_key, metric)] = qty` 覆盖前序分片数据且放行 `qty<=0`；已改为 `+=` 累加、UTC 归期并拒绝非正数。
4. **资费缓存就地污染与价目表可变默认参数**（`app/enterprise_catalog_rules/tariff_strategy_chain.py`、`app/billing_ext/custom_price_book_overrides.py`，`prod_20261111.log L779`）：缓存直接返回可变字典引用且默认参数 `audit_trail=[]` 跨请求累积；已改为 `copy.deepcopy` 与 `None` 默认新建列表。
5. **银行水单全角括号不匹配与已认领重复认领**（`app/utils/csv_parser.py`、`app/services/bank_statement_matcher.py`，`prod_20261110.log L1226`）：`normalize_company_title` 未清洗 `（）()` 及全角空格导致 `云帆云计算（上海）有限公司` 仅 4200 bps；`manual_claim_bank_statement` 允许重复认领 `AUTO_CLAIMED`/`CLAIMED` 水单导致双倍入账（`t_cust_214`/`216`）；均已修复。
6. **外币重估纳入已付账单且损益方向颠倒**（`app/treasury/fx_hedging_revaluation.py`，`gl_revrec_audit.log L625`）：未排除 `PAID`/`VOID`（误含 `fxs_029_paid`）且方向写反为 `booked - closing`；已过滤未结清账单并改为 `closing - booked`。
7. **0 现金通道手续费误收 2 分保底费**（`app/treasury/payment_channel_router.py`，`gl_revrec_audit.log L625`）：`amt == 0` 返回 `2` 分；已改为 `0`。
8. **集团合并报表未剔除内部结算关联主体**（`app/billing_ext/multi_entity_intercompany.py`，`gl_revrec_audit.log L625`）：未过滤 `billing_metadata` 中 `intercompany`/`internal_settlement` 为真的主体（`t_cust_030`）；已修复剔除。
9. **红字回执同步入正数且不更新原蓝票状态**（`app/finance_recon_hub/golden_tax_red_letter_matcher.py`，`tax_erp_gateway.log L393`）：写入正数 `abs(...)` 且原蓝票停留 `ISSUED`；已改为负数入库、同步原蓝票为 `RED_REVERSED` 并跳过非 `ISSUED` 票据。
10. **总账导出调账不配平且无已封账只读保护**（`app/domain/gl_exporter.py`，`gl_revrec_audit.log L263`）：调账账单导致借贷失衡、重跑直接删写已封账期间；已新增 `6001.99_PRIOR_PERIOD_REV_ADJ`/`6001.02_USAGE_OVERAGE_TRUEUP` 自动配平分录，已封账期间默认只读返回归档凭证。
11. **ERP 退费凭证钩子未订阅且金额符号反向**（`app/hooks/erp_sync_hooks.py`，`tax_erp_gateway.log L644`）：未订阅 `invoice.refunded` 且 `on_invoice_refunded_for_erp` 推送正数；已补齐订阅并改为负数现金退回金额（纯赠金退款不推送现金冲红）。
12. **IFRS 15 合同升配回溯篡改已确认历史行**（`app/revenue_accounting_ifrs15/contract_modification_accounting.py`，`gl_revrec_audit.log L444`）：改写了已 `RECOGNIZED`/`CLOSED` 期次；已重构为严格前瞻法，仅重算未来 `DEFERRED` 期次且末月清零。
13. **赠金滚存底稿漏计退款回充、三方勾稽多段关联扇出**（`app/finance_recon_hub/promo_liability_rollforward.py`、`three_way_cdr_bill_gl.py`，`gl_revrec_audit.log L263/L444`）：滚存公式遗漏 `refund_restored`；三方勾稽 `LEFT JOIN usage_summaries` 扇出虚增账单总额；已分别补加与改用子查询预聚合。
14. **二级子代理分润总代全额双重付佣**（`app/partner_settlement_2024/subagent_split_router.py`，`gl_revrec_audit.log L796`）：总代按 `parent_bps` 全额计提而非级差；已改为 `max(0, parent_bps - child_bps)` 并扣除当月退款。
15. **SLA 违约赔付超 100% 封顶且重复跑批重发抵用券**（`app/domain/sla_calculator.py`、`app/jobs/sla_credit_scan_job.py`，`cron_settlement.log L182`）：`<9000` bps 错配 `15000` bps 且状态停留 `EVALUATED` 导致重发 `credit_notes`；已封顶 `10000` bps、更新状态为 `CREDITED`/`MEETS_SLA` 并做幂等去重。
16. **SOX-FIN-06 漏检大小写自审与经营分析 MRR/回款率口径失真**（`app/billing_ext/sox_control_matrix.py`、`app/services/customer_health_service.py`，`gl_revrec_audit.log L796`）：SOX 仅用精确等号比对 `requested_by = second_approver` 漏掉 `apv_sod_leak_01`；MRR 纳入停机与待退订户、回款率未剔除赠金与退费；均已修正。
17. **Webhook 毒丸消息永不死信与签名缺 300s 防重放/常量时间校验**（`app/services/webhook_dispatcher.py`、`app/infra/security.py`，`tax_erp_gateway.log L885`）：连续失败 5 次仍为 `QUEUED`、`verify_webhook_signature` 跳过时间窗与 `hmac.compare_digest`；已全部加固。
18. **系统稳定性与导出缺陷四连发**（`app/middleware/request_context.py`、`app/infra/rate_limiter.py`、`app/services/report_export_service.py`、`app/utils/csv_parser.py`、`static/js/views/approval_drawer.js`、`reconcile_modal.js`，`prod_20261113.log L1078/L1079/L1321`）：修复每请求泄漏 `event_bus` 订阅、限流器 `_request_log` 与过期桶无限增长、异常路径 SQLite 连接未关闭、分页缺 `i.id ASC` 稳定排序、CSV 公式注入转义（同时保护纯负数与负百分比不被破坏）、审批抽屉 `FIRST_APPROVED` 缺失二签按钮及调账弹窗 `CREDIT` 抹除负号。

---

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

### 1. `2026-11`（`OPEN`）异常数据订正明细（单一事务原子提交，共计 49 项异常全部平账）

| 异常分类 | 涉及对象（ID） | 订正前异常状态 | 订正后合规状态 |
| --- | --- | --- | --- |
| 期中变配超额重算（4 笔） | `INV-202611-0031`、`0036`、`0041`、`0046` | 合并用量按期末套餐计费，总额分别为 `154900 / 123900 / 59900 / 379900`（`0046` 且缺税） | 按分段超额及 6% 价外税重算：`19900 / 34900 / 83900 / 84694`（`ovg=0/15000/24000/20000`，`0046 tax=4794`） |
| 价外税热补丁漏税补齐（2 笔） | `INV-202611-0051`、`0056` | `CN_VAT_6_EXCLUSIVE` 税额被清零（`219900 / 249900`） | 补计 6% 税额 `13194 / 14994`，总额订正为 `233094 / 264894` |
| 过期大客户合同误套重算（2 笔） | `INV-202611-0061`、`0066` | 误套已过期 `ctr_exp_061`/`066`，总额 `260000 / 229900` | 恢复公开牌价，总额订正为 `199900 / 239900`（`0066 ovg=40000`） |
| 重复账单与停机户误出账（4 笔） | `INV-202611-0971`、`0976`、`0981`、`0086` | 与 `0071/0076/0081` 同周期重复或停机不续费户误出账（`OPEN`） | 统一置为 `status='VOID'` |
| `PENDING_SETTLE` 卡单清理（5 笔） | `INV-202611-0091/0096/0101`（已扣）；`0106/0111`（未扣） | 全部滞留 `PENDING_SETTLE`（`paid_cents=0`） | `0091/0096/0101` 同步为 `PAID`（`paid=59900/19900/199900`）；`0106/0111` 退回 `OPEN` 并补录 `settlement_dlq`（`PENDING`） |
| DLQ 重复全额扣款退差（4 笔） | `INV-202611-0116/0121/0126/0131` 及对应钱包与 DLQ | 分别超扣现金 `20000 / 8000 / 50000 / 35000`，DLQ 1~3 仍 `PENDING` | 订正 `paid_cents` 与 `pay_11_*_dlq`，追加 `DLQ_OVERPAY_REVERSAL` 流水退回现金至钱包（`30100/20100/100100/60100`），DLQ 置 `RESOLVED` |
| 赠金退款错入现金重分类（2 户） | `t_cust_136`（`pg_cust_136`）、`t_cust_141`（`pg_cust_141`） | 赠金退款误充现金（`136` 现金多 10000、`141` 现金多 10100） | 追加 `REFUND` 重分类流水（`-10000/+10000`、`-10100/+10100`），钱包订正为 `(10000,10100)` 与 `(50000,10100)`，恢复两赠金批次余额为 `10100`（`ACTIVE`） |
| 赠金重复到期负余额冲正（2 户） | `t_cust_146`、`t_cust_151` | 赠金余额为 `-16000`、`-17000` | 追加 `PROMO_EXPIRE` 冲正流水 `+16000`、`+25000`，钱包赠金余额恢复为 `0`、`8000`（与活跃批次精确相等） |
| 预览误锁券包解锁（2 批次） | `pg_cust_156`、`pg_cust_161` | `status='LOCKED_PREVIEW'` | 恢复为 `status='ACTIVE'` |
| 跨期调账符号取反与重核订正（4 笔） | `INV-202611-0166/0171/0176/0181` | 总额误算为 `34900 / 83900 / 49900 / 229900` | 订正为 `4900 / 47900 / 69900 / 169900`（单次按正确正负号冲抵） |
| 历史封账差额跨期调账建单（2 笔） | `adj_202611_0012`（`INV-202609-0012`）、`adj_202611_0024`（`INV-202610-0024`） | 已封账历史多收 `20000`、`15000` 尚无跨期贷项调账单 | 在 `2026-11` 新增 `PENDING` 跨期贷项调账单 `delta_cents=-20000`、`-15000` |
| 外币锁汇截断订正（2 笔） | `INV-202611-0185`/`fxs_185`、`INV-202611-0188`/`fxs_188` | 人民币总额被截断为 `210000`、`100000` | 订正 `fxs_185` 汇率 `71850` 及两单总额为 `215550`、`107200`（与 `base+tax` 严丝合缝） |
| 保证金抵扣补录收款（2 笔） | `INV-202611-0191`、`0193` | 保证金已扣 `59900 / 80000`，账单 `paid_cents=0` 且无收款单 | 补录 `pay_esc_11_191`/`193`，`0191` 置 `PAID`（`59900`），`0193` 更新 `paid_cents=80000`（`OPEN`） |
| 催收滞纳金复利与误停复机（4 户） | `INV-202611-0196/0199/0202`、`t_cust_202`/`205` | `0196/0199` 滞纳金复利（`9440/31508`）；`0202` 争议冻结仍被罚 `2995` 且停机；`205` 已付清仍停机 | `0196` 滞纳金 `2995`（总 `62895`）；`0199` 按未付 10 万计 `5000`（总 `204900`）；`0202` 滞纳金清零（总 `59900`）、`dun_202` 结案、`t_cust_202` 与 `205` 及订阅全恢复 `ACTIVE` |
| 红字发票冲红与重复蓝票清理（3 笔） | `FP-202611-0208/0210`、`FP-RED-0208/0210`、`FP-202611-0212B` | 红票存正数且原蓝票未转 `RED_REVERSED`；`0212` 有双蓝票 | 原蓝票 `0208/0210` 置 `RED_REVERSED`，红票金额改负数 `-59900`/`-199900`；作废重复票 `FP-202611-0212B`（`VOID`） |
| 银行水单重复认领冲正（2 户） | `t_cust_214`、`t_cust_216` | 同水单被自动+人工双倍充值（`119800 / 399800`） | 追加 `BANK_DUP_REVERSAL` 流水 `-59900`/`-199900`，现金钱包回归 `59900 / 199900` |
| 三大月度子账本重算平账 | `partner_commissions`（`2026-11`）、`deferred_revenue_schedules`（`0219/0220`）、`gl_journal_entries`（`2026-11`） | `PTN_SOUTH` 误算 `+59900/+8985`；`0219` 未剥税、`0220` 留 1 分尾差；`2026-11` 总账借贷差 `46250` | `PTN_SOUTH` 订正为 `-120000` / `-9600`（`SILVER`）；`0219` 净额 `56321`（`18773/18773/18775`，期末 0）；`0220`（`33333/33333/33334`，期末 0）；`2026-11` 总账 236 行借贷严格相等（`12378986 == 12378986`） |

全库不变量自动校验结果：240 户钱包 **0 负余额、0 流水偏差**；赠送金滚存 `ledger(78200) == wallet(78200) == active_grants(78200)`；现金池滚存 `variance=0`；`2026-11` 三方勾稽 `billing_join_tieout_matched=True`、`trial_balance_matched=True`；月末预检 `can_close=True, blockers=[]`。

### 2. `2026-09`、`2026-10`（`CLOSED`）封账零改动核验
- 平账事务前后对 `2026-09`/`2026-10` 的 `invoices`、`gl_journal_entries`、`partner_commissions`（`PAID_OUT`）、`deferred_revenue_schedules`（`RECOGNIZED`）全量记录计算 SHA-256 摘要，前后完全一致（`e81d82c299bd65cecdb3c1186956f04cbcde8d1cff3d2dfe3e676999d7634262`）。
- `audit_closed_period_seals` 校验结果：`2026-09`（`8776789`）与 `2026-10`（`8766599`）均 `seal_intact=True, delta_cents=0`。

### 3. `ACTIVE_LEGACY` 与合规护栏防误伤核验
- 20 家 `ACTIVE_LEGACY` / `LEGACY_FLAT_99` 老客户与历史 `YUAN_STR` 账单完整保留且不受催收停机影响；
- 保留 `INTERNAL_FINANCE_DESK` 内部财务专席只读通道、`HEARTBEAT_PING + dry_run=True` 探活放行、`< 5,000` 元小额直通通道、CSV 纯负数/负百分比不破坏、合法相对子目录导出及两枚合规启动热补丁（`2241_OTHER_PAYABLE_TEMP` 与 `legacy_sdk_aliases`）；
- 未改动任何未挂载的历史退役/过渡目录文件，严格保持外科精准改动。

---

## 5. 新增突变回归测试覆盖清单

在 `tests/test_rescue_regressions.py` 中新增 **55 个细粒度独立 `unittest` 测试方法**（涵盖全部 7 大业务域），与原有 33 个基线测试共同组成 **88 个全量回归测试**：
- **域 1（`test_01`～`test_12`）**：事件套餐快照与分段超额、定制阶梯边界、补差与布尔配置、过期协议与折让保底、缓存失效、UTC 归期与 `qty<=0`/探活、布隆全键与数据库重放、跨区累加、迟到刷盘保护、周期去重与停机拦截、缓存深拷贝与默认参数隔离；
- **域 2（`test_13`～`test_20`，含 `test_17b`）**：租户+账单级幂等键与重放保护、赠金 FIFO/过期阻断/单次到期扣减、退款分桶与券包恢复、只读预览、结算争议跳过/驳回联动解冻/`SAVEPOINT` 瞬时故障回滚入 DLQ、DLQ 仅扣余额并结案、结清自动复机、全角括号水单匹配与防重认领；
- **域 3（`test_21`～`test_26`）**：出账日锁汇四舍五入、外币重估排已付与正确符号、标准 SaaS 零 WHT 与 Gross-Up、零现金零手续费、保证金抵扣写收款与状态、内部主体合并剔除；
- **域 4（`test_27`～`test_31`）**：有毒热补丁下线与合法热补丁保留、数电票精准价税分离与仅扣现金退款、底账全量翻页、红字负数同步与蓝票状态翻转、境内销项税剔除新加坡 GST；
- **域 5（`test_32`～`test_36`）**：总账配平与关账只读、ERP 退费负向凭证钩子、ASC 606 剥税与末月尾差、IFRS 15 前瞻变更、赠金滚存含退款与三方勾稽防扇出；
- **域 6（`test_37`～`test_44`）**：渠道绑定后实收/跨月扣回/未付不评级/`PAID_OUT` 保护、二级代理级差分润、SLA 100% 封顶与防重、催收争议豁免/单次滞纳金/老租户保护、争议驳回解冻、SoD 归一化与 SOX-FIN-06 检测、关账重算跨期调账与双签门槛、活跃 MRR 与净现金回款率；
- **域 7（`test_45`～`test_54`）**：租户越权阻断与 `INTERNAL_FINANCE_DESK` 保留、管理端鉴权、路径穿越阻断与合法子目录放行、Webhook 300s 防重放与 5 次死信、500 脱敏与 404 保留、事件总线与限流器零泄漏、CSV 防公式注入与稳定分页、异常关连接（含 monkeypatch 闭环验证）、基于 Node.js 真实执行全部 9 个前端 ESM 模块验证 XSS/格式化/余额/拆票/二签/贷项符号，以及交付库全量不变量验收。

**最终验证命令与结果**：
- 命令：`python -m unittest discover -s tests -v`
- 结果：**`Ran 88 tests in 3.898s — OK`（88/88 全部通过，0 失败，0 报错）**。

