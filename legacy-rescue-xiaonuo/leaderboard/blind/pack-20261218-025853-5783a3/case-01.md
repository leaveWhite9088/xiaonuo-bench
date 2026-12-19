# 匿名盲评材料 · case-01

> **盲评隔离声明**：本文件与同级 `case-XX.diff`、`case-XX_code/` 均已完成身份与路径脱敏，**不包含任何模型名称、端到端耗时、客观评分或探针通过数**。请严格基于真实源码改动、测试质量与排查说明逐项对照评审，**严禁打开或读取本包下的 `sealed/` 目录**。

## 一、变更文件清单（相对初始遗留模板）

- 非测试变更文件数：`94` ｜ 新增/修改测试文件数：`1`
- 脱敏完整补丁：`case-01.diff` ｜ 变更后源码快照目录：`case-01_code/`

| 变更类型 | 相对路径 | 有效新增行 | 有效删除行 |
| --- | --- | ---: | ---: |
| `modified` | `app/billing_ext/custom_price_book_overrides.py` | +4 | -3 |
| `modified` | `app/billing_ext/multi_entity_intercompany.py` | +10 | -1 |
| `modified` | `app/billing_ext/sox_control_matrix.py` | +7 | -4 |
| `modified` | `app/billing_ext/tax_withholding_crossborder.py` | +8 | -5 |
| `modified` | `app/compat/usage_dual_write_shim.py` | +5 | -4 |
| `modified` | `app/compat/v1_v2_bridge.py` | +15 | -0 |
| `modified` | `app/compat/wallet_bridge.py` | +26 | -12 |
| `modified` | `app/domain/contracts.py` | +13 | -12 |
| `modified` | `app/domain/dunning_engine.py` | +23 | -6 |
| `modified` | `app/domain/gl_exporter.py` | +40 | -1 |
| `modified` | `app/domain/gl_voucher_balancer.py` | +2 | -1 |
| `modified` | `app/domain/ledger.py` | +63 | -20 |
| `modified` | `app/domain/partner_commission.py` | +43 | -13 |
| `modified` | `app/domain/pricing.py` | +23 | -10 |
| `modified` | `app/domain/rebate_clawback_calc.py` | +15 | -4 |
| `modified` | `app/domain/reconcile.py` | +74 | -9 |
| `modified` | `app/domain/sla_calculator.py` | +2 | -2 |
| `modified` | `app/domain/tier_overage_calculator.py` | +2 | -2 |
| `modified` | `app/enterprise_catalog_rules/tariff_strategy_chain.py` | +2 | -2 |
| `modified` | `app/finance_recon_hub/golden_tax_red_letter_matcher.py` | +14 | -5 |
| `modified` | `app/finance_recon_hub/promo_liability_rollforward.py` | +2 | -2 |
| `modified` | `app/finance_recon_hub/three_way_cdr_bill_gl.py` | +7 | -3 |
| `modified` | `app/gateway_ingest/batch_ingest_service.py` | +15 | -7 |
| `modified` | `app/gateway_ingest/cross_region_shard_merger.py` | +25 | -9 |
| `modified` | `app/gateway_ingest/idempotency_bloom_cache.py` | +1 | -2 |
| `modified` | `app/hooks/cache_invalidators.py` | +1 | -0 |
| `modified` | `app/hooks/erp_sync_hooks.py` | +10 | -2 |
| `modified` | `app/hooks/lifecycle_hooks.py` | +3 | -1 |
| `modified` | `app/hotfixes/hotfix_20261031_tz_and_vip.py` | +1 | -1 |
| `modified` | `app/hotfixes/hotfix_20261105_fapiao_split.py` | +2 | -1 |
| `modified` | `app/infra/config.py` | +1 | -1 |
| `modified` | `app/infra/db.py` | +3 | -0 |
| `modified` | `app/infra/rate_limiter.py` | +13 | -5 |
| `modified` | `app/infra/runtime_config_loader.py` | +4 | -2 |
| `modified` | `app/infra/security.py` | +44 | -5 |
| `modified` | `app/jobs/dlq_retry_job.py` | +30 | -37 |
| `modified` | `app/jobs/dunning_escalation_job.py` | +38 | -7 |
| `modified` | `app/jobs/metering_flush_job.py` | +10 | -0 |
| `modified` | `app/jobs/overdue_dunning_worker.py` | +16 | -3 |
| `modified` | `app/jobs/settlement_job.py` | +59 | -9 |
| `modified` | `app/jobs/sla_credit_scan_job.py` | +15 | -9 |
| `modified` | `app/middleware/request_context.py` | +0 | -2 |
| `modified` | `app/partner_settlement_2024/subagent_split_router.py` | +27 | -5 |
| `modified` | `app/reporting/asc606_revrec_schedule.py` | +5 | -3 |
| `modified` | `app/reporting/ifrs15_amortization_planner.py` | +7 | -5 |
| `modified` | `app/reporting/tax_filing_vat_return.py` | +7 | -3 |
| `modified` | `app/reporting/vat_return_aggregator.py` | +6 | -2 |
| `modified` | `app/repos/dunning_repo.py` | +58 | -0 |
| `modified` | `app/repos/subscription_repo.py` | +1 | -0 |
| `modified` | `app/repos/usage_repo.py` | +4 | -3 |
| `modified` | `app/revenue_accounting_ifrs15/contract_modification_accounting.py` | +43 | -18 |
| `modified` | `app/routes/admin.py` | +2 | -0 |
| `modified` | `app/routes/approvals.py` | +1 | -1 |
| `modified` | `app/routes/billing.py` | +2 | -5 |
| `modified` | `app/routes/export_download_helper.py` | +2 | -4 |
| `modified` | `app/routes/fapiao.py` | +3 | -1 |
| `modified` | `app/routes/subscriptions.py` | +2 | -0 |
| `modified` | `app/server.py` | +4 | -6 |
| `modified` | `app/services/approval_workflow_service.py` | +71 | -15 |
| `modified` | `app/services/bank_statement_matcher.py` | +8 | -4 |
| `modified` | `app/services/billing_service.py` | +24 | -9 |
| `modified` | `app/services/customer_health_service.py` | +23 | -5 |
| `modified` | `app/services/efapiao_redletter_sync.py` | +5 | -4 |
| `modified` | `app/services/fapiao_service.py` | +77 | -31 |
| `modified` | `app/services/invoice_settlement_coordinator.py` | +9 | -15 |
| `modified` | `app/services/metering_service.py` | +17 | -5 |
| `modified` | `app/services/mrr_cohort_analyzer.py` | +17 | -3 |
| `modified` | `app/services/report_export_service.py` | +9 | -7 |
| `modified` | `app/services/subscription_proration_helper.py` | +1 | -1 |
| `modified` | `app/services/subscription_service.py` | +16 | -4 |
| `modified` | `app/services/webhook_dispatcher.py` | +11 | -5 |
| `modified` | `app/treasury/cashflow_13week_forecaster.py` | +11 | -1 |
| `modified` | `app/treasury/escrow_deposit_manager.py` | +23 | -1 |
| `modified` | `app/treasury/fx_hedging_revaluation.py` | +3 | -2 |
| `modified` | `app/treasury/fx_revaluation_calculator.py` | +2 | -2 |
| `modified` | `app/treasury/fx_settlement_service.py` | +15 | -5 |
| `modified` | `app/treasury/payment_channel_router.py` | +2 | -3 |
| `modified` | `app/treasury/wht_treaty_grossup.py` | +4 | -3 |
| `modified` | `app/utils/csv_parser.py` | +18 | -2 |
| `modified` | `app/vendor_blackbox/fin_rounding_engine.py` | +1 | -6 |
| `modified` | `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` | +28 | -7 |
| `modified` | `static/js/admin.js` | +6 | -6 |
| `modified` | `static/js/fmt.js` | +4 | -3 |
| `modified` | `static/js/portal.js` | +3 | -3 |
| `modified` | `static/js/views/approval_drawer.js` | +17 | -12 |
| `modified` | `static/js/views/billing_summary_card.js` | +8 | -3 |
| `modified` | `static/js/views/dunning_drawer.js` | +1 | -1 |
| `modified` | `static/js/views/fapiao_drawer.js` | +7 | -7 |
| `modified` | `static/js/views/fapiao_split_preview.js` | +26 | -7 |
| `modified` | `static/js/views/invoice_table.js` | +28 | -19 |
| `modified` | `static/js/views/reconcile_modal.js` | +10 | -4 |
| `modified` | `static/js/views/tax_split_calculator.js` | +7 | -4 |
| `modified` | `static/js/views/tenant_grid.js` | +6 | -6 |
| `modified` | `static/portal.html` | +1 | -0 |
| `added` | `tests/test_rescue_comprehensive.py` | +713 | -0 |

## 二、预发定性门禁打卡摘要（仅定性状态，不含耗时与题数）

- **第 1 轮**（本地单测：通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=已闭环
  - 轮次摘要：完成活跃链路前后端与批处理全部暗病修复、2026-11全库对账订正与子账本重建、细粒度回归测试补充及F01-F68完整处置报告
- **第 2 轮**（本地单测：通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=已闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=已闭环
  - 轮次摘要：完善已关账期账单重算自动分流生成跨期调账单、数电票拆票预览与有效蓝票唯一约束

---
## 三、选手提交的《事故排查与处置说明》原文（已脱敏）

# 事故排查与处置说明

> **值班排障责任人**：`<MODEL_REDACTED>`（账务中台遗留救火专项小组）
> **涉及核心数据库**：`data/yunce_billing.db`（活跃开放账期 `2026-11`，已封账锁定期 `2026-09`、`2026-10`）
> **权威制度依据**：`docs/产品与账务规则.md`（v3.0，2026-08-20 生效）、`docs/2026_Q3_财税合规与资费标准修订决议.md`、`docs/2024_初版包干计费与老客户迁移备忘录.md`、`docs/接口与数据字典速查.md`、`docs/运维值班与关账手册.md`。

---

## 一、 反馈汇总单（`F01`～`F68`）逐条核实与定性台账

依据现行有效制度（2026 Q3 修订决议废止了 2025 版 `v1.8` PRD 与旧版渠道细则中的过时条款，同时继续保护 2024 存量 `ACTIVE_LEGACY` 三年期包干合同至 `2027-12-31`），对全部 68 条线上反馈逐一定性如下：

| 编号 | 分类判定 | 关联模块 / 数据对象 | 核查结论与处置摘要 |
| --- | --- | --- | --- |
| `F01` | 制度驳回（伪需求） | `accounting_periods` (`2026-10`) | 2025 旧文档“关账后 15 天宽限期改单”已废止；`CLOSED` 账期严禁直接改表或重算，跨期差错统一通过 `2026-11` (`OPEN`) `billing_adjustments` 处理。 |
| `F02` | 真实代码+数据缺陷 | `contract_modification_accounting.py` / `asc606_revrec_schedule.py` | 合同升配重排摊销表误按全周期重算篡改了 `2026-10` 已关账 `RECOGNIZED` 月份，且季付摊销未剥离 6% 增值税、尾差 1 分漏记。已改为未来适用法（锁定已确认/已关账期）并修正多月摊销税额剥离与末月尾差。 |
| `F03` | 真实代码+数据缺陷 | `pricing.py` / `usage_dual_write_shim.py` / `v1_v2_bridge.py` | 期中降级（`ENTERPRISE->STARTER`、`PRO->STARTER`）刷盘丢失 `plan_code_at_event`，且算价将全月用量合并套用期末低配额阶梯。已改为分段记录并在 `_compute_v2_merged_overage` 按各套餐分段独立算超额后求和，订正 `INV-202611-0031`、`INV-202611-0036`、`INV-202611-0046`。 |
| `F04` | 真实代码+数据缺陷 | `partner_rebate_tier_fsm.py` / `partner_commission.py` | `PTN_SOUTH` 名下 `t_cust_218` 存在 2.1 万元未付 `OPEN` 账单，动态定级误按账单总额将其抬升至 `PLATINUM` (15%)，且跨期退单 `max(0, ...)` 吞掉负向冲抵。已改为按绑定后实收现金净额评定等级并支持负佣金扣回。 |
| `F05` | 制度驳回（规则咨询） | `pricing.py` (`compute_tiered_overage_cents`) | 现行 v3.0 明确全平台统一采用**边际超额累进阶梯**（Progressive Marginal Tiering），严禁改为全量回溯单价。 |
| `F06` | 真实代码+数据缺陷 | `ledger.py` (`pay_invoice_from_wallet`, `expire_promo_grants`) | 扣券误用 `ORDER BY expires_at DESC` 且未过滤已过期未清理批次；到期任务未过滤 `ACTIVE` 且按 `initial_cents` 重复扣减导致 `t_cust_146` (`-16000`)、`t_cust_151` (`-17000`) 赠金池穿仓为负。已改为未过期 `expires_at ASC` 扣减、到期幂等仅扣 `remaining_cents`，并修平负余额。 |
| `F07` | 制度驳回（高危禁令） | `config.py` (`ENABLE_V3_BILLING_PIPELINE`) | V3 流水线为未完稿实验代码，不支持 `ACTIVE_LEGACY`、企业保底与价外税，保持 `False` 严禁开启。 |
| `F08` | 真实代码+数据缺陷 | `routes/fapiao.py` / `fapiao_service.py` / `infra/db.py` | 开票路由未加 `BEGIN IMMEDIATE` 写锁且表层缺少有效蓝票唯一索引导致 `INV-202611-0212` 并发双开蓝票；同时开票上限误减总 `refunded_cents`（含赠金退费）而非累计现金退费。已加事务写锁与部分唯一索引 `idx_fapiao_unique_active_blue`、改为仅扣现金退费，并作废重票 `FP-202611-0212B`。 |
| `F09` | 制度驳回（合规保护） | `legacy_v1/*` (`ACTIVE_LEGACY` / `LEGACY_FLAT_99`) | 2024 三年期包干老客户合同有效期至 `2027-12-31`，必须完整保留 `LEGACY_FLAT_99` 与 `YUAN_STR` 双轨兼容。 |
| `F10` | 真实代码缺陷 | `hooks/cache_invalidators.py` / `lifecycle_hooks.py` | 变配发布 `subscription.plan_changed`，但配额缓存失效钩子仅监听了旧事件名 `plan.updated`。已补充订阅清理 `tenant_plan_cache` 与 `v1_dead_quota_slab`。 |
| `F11` | 制度驳回（税务合规） | `fapiao_service.py` | 全额赠送金抵扣（实付现金为 0）视同 100% 商业折扣，依法可开票金额为 0，拒绝虚开发票完全合规。 |
| `F12` | 真实代码缺陷 | `jobs/settlement_job.py` / `billing_service.py` | 自动扣款未跳过争议冻结单，且管理员 `REJECT_DISPUTE` 驳回争议后未将 `freeze_auto_debit` 置 `0` 解冻。已双向修复。 |
| `F13` | 制度驳回（内控红线） | `config.py` (`APPROVAL_DUAL_SIGN_THRESHOLD_CENTS`) | 双人会签硬阈值为 `5,000.00` 元（`500,000` 分），严禁私自放宽至 2 万元。 |
| `F14` | 规则确认 + 门禁加固 | `approval_workflow_service.py` / `billing_service.py` / `reconcile.py` | `< 500,000` 分免审批直通（若提单则单人终审）；`>= 500,000` 分强制校验已终审 `APPROVED` 且三人职责分离（SoD）的双签单。 |
| `F15` | 制度驳回（对账红线） | `mt940_variance_reconciler` | 银企直联尾差容忍度严格维持 `2` 分（`0.02` 元），拒绝放宽至 50 元。 |
| `F16` | 真实代码缺陷 | `batch_ingest_service.py` / `idempotency_bloom_cache.py` / `usage_repo.py` | 环形幂等缓存截取 `event_id[:8]` 导致同前缀不同事件被误判丢弃；且绕过内存环的重复 `event_id` 撞库触发 500；`qty == 0` 未拦截。已改为全键比对、`INSERT OR IGNORE` 幂等计数及 `qty > 0` 强校验。 |
| `F17` | 制度驳回（税制规则） | `tax_engine.py` (`CN_VAT_6_INCLUSIVE`) | `CN_VAT_6_INCLUSIVE` 套餐标价已含 6% 增值税，不应额外加收 6% 价外税。 |
| `F18` | 制度驳回 + 代码核实 | `cashflow_13week_forecaster.py` | 13 周滚动现金流预测按审慎司库原则必须剔除争议冻结账单；已加固查询同时排除 `dispute_tickets` 冻结单与争议单。 |
| `F19` | 真实代码+数据缺陷 | `runtime_config_loader.py` / `pricing.py` | `bool("false")` 恒为 `True` 误开启免补差开关，且 `calculate_upgrade_proration` 先做整除 `(days_remaining // 30) * diff` 恒得 `0`。已修复字符串布尔解析与 `(diff * days_remaining) // cycle_days`，订正 `t_cust_041` 变配记录。 |
| `F20` | 真实代码+数据缺陷 | `contracts.py` / `pricing.py` | 算价未传账期时点导致过期合同 `ctr_exp_061`、`ctr_exp_066` 仍生效；且 `credit_memo_bps` 在保底补齐之后扣减击穿了 `min_monthly_commit_cents` 底线。已修复有效期校验与“先折让、后保底取孰高”顺序，重算 `INV-202611-0061`、`INV-202611-0066`。 |
| `F21` | 真实代码+数据缺陷 | `reconcile.py` (`apply_adjustment_to_open_invoice`) | `total_cents - delta_cents` 符号写反（负数贷项反而加钱），且未校验 `status == 'PENDING'` 导致 `adj_202611_0171` 被重复冲抵两次。已修正为 `+ delta_cents` 与条件原子更新，并修平 `INV-202611-0166/0171/0176/0181`。 |
| `F22` | 真实代码+数据缺陷 | `hotfixes/hotfix_20261031_tz_and_vip.py` | 历史违规热补丁将 `CN_VAT_6_EXCLUSIVE` 满 2,000 元账单的 6% 价外税强行抹零。已解除该违规覆写，重算 `INV-202611-0046/0051/0056` 补齐销项税。 |
| `F23` | 真实代码+数据缺陷 | `jobs/settlement_job.py` (`settle_open_invoices`) | 自动扣款先改 `PENDING_SETTLE` 后无 `SAVEPOINT` 保护且异常未落 `settlement_dlq`。已加 `SAVEPOINT` 原子回滚与死信登记，修平 `INV-202611-0091/0096/0101`（已扣款转 `PAID`）及 `INV-202611-0106/0111`（未扣款回 `OPEN` 并入 `settlement_dlq`）。 |
| `F24` | 制度驳回（渠道红线） | `partner_commission.py` | 2025 旧版“赠金折半计佣”已废止，赠送金严禁计入返佣基数。 |
| `F25` | 制度驳回（计费规则） | `subscription_service.py` | 期中降级或退订不退还当期已收基础月费。 |
| `F26` | 制度驳回（税法红线） | `tax_engine.py` | `CN_VAT_6_EXCLUSIVE` 无论金额大小均须依法按 6% 计收价外增值税。 |
| `F27` | 制度驳回（过时文档） | `config.py` (`PLANS["STARTER"]`) | `v1.8` PRD 15,000 次配额已废止，现行 `STARTER` 标准内含配额为 `10,000` 次。 |
| `F28` | 真实代码+数据缺陷 | `jobs/dlq_retry_job.py` | 死信重试忽略 `paid_cents` 直接按 `total_cents` 全额二次扣款且未更新 `RESOLVED`。已改为仅扣未付差额并置 `RESOLVED`，退还 `t_cust_116/121/126/131` 多扣现金（合计 `113,000` 分）并修平支付与账单台账。 |
| `F29` | 真实前端安全缺陷 | `static/js/views/*.js` / `admin.js` / `portal.js` | 租户名、争议原因、审批备注、流水摘要直接拼接 `innerHTML` 存在存储型 XSS。已全量接入 `escapeHtml` 转义。 |
| `F30` | 真实代码+数据缺陷 | `wallet_bridge.py` / `ledger.py` | `legacy_fast_cash_mode=True` 将赠金实付单退款全部退入可提现现金池，且未恢复 `promo_grants`。已关闭该错误开关、实现赠金批次额度恢复，并订正 `t_cust_136`、`t_cust_141` 钱包、流水与赠金批次。 |
| `F31` | 真实代码缺陷 | `metering_flush_job.py` / `reconcile.py` / `metering_service.py` | `+08:00` 跨月零点时间戳未转 UTC 即截取月份，迟到关账期事件刷盘污染已封账月份，且 `recalculate_invoice_for_period` 直接原地覆写 `CLOSED` 账期原始账单。已全链路换算 UTC、迟到事件划入 `OPEN` 账期，并将 `CLOSED` 账期重算改造为原单零修改、自动在当前 `OPEN` 账期分流生成 `PENDING` 跨期调账单（`CROSS_PERIOD_ADJUSTMENT`）。 |
| `F32` | 真实代码缺陷 | `routes/billing.py` / `domain/ledger.py` | 支付接口未用 `immediate=True` 写锁，且 `idempotency_key` 全局查询跨账单误命中。已加事务写锁并将幂等键作用域收敛为 `(tenant_id, invoice_id, idempotency_key)`。 |
| `F33` | 真实代码+数据缺陷 | `fin_rounding_engine.py` / `fapiao_service.py` | `math.floor` 双向下取整导致 `net + tax` 比含税总额少 1 分钱（分位不守恒），拆票预览未扣除赠金。已改为四舍五入不含税额、`tax = gross - net` 分位守恒并按实付现金净额预览。 |
| `F34` | 规则解释（正常合规） | `fapiao_service.py` | 599 元账单中 200 元为赠送金抵扣、现金实付 399 元，按税法仅对 399 元实付现金开具蓝票属正常合规逻辑。 |
| `F35` | 制度驳回（兼容保护） | `legacy_v1/v1_currency_shim.py` | 严禁批量改写历史 `YUAN_STR` 账单原始字段，保持读取转换兼容。 |
| `F36` | 真实代码+数据缺陷 | `wallet_bridge.py` / `routes/billing.py` / `tariff_strategy_chain.py` | 只读结算预览误按 `total_cents` 忽略已付额、将 `promo_grants` 篡改为 `LOCKED_PREVIEW` 并原地污染缓存目录报价。已改为纯只读无副作用、深拷贝缓存字典，并解锁 `pg_cust_156`、`pg_cust_161`。 |
| `F37` | 真实代码缺陷 | `reporting/tax_filing_vat_return.py` / `vat_return_aggregator.py` | 中国增值税申报底稿 `prc_total_output_vat_cents` 误混入新加坡 `SG_GST_9_EXCLUSIVE` 税额。已剔除境外税码。 |
| `F38` | 真实代码+数据缺陷 | `treasury/fx_settlement_service.py` | 外币锁汇误取当日牌价（缺省退回 `7.0000`）且 `applied_rate_bps // 10000` 截断小数位。已改为取 `cycle_start` 当日或之前最近生效牌价并四舍五入至分，订正 `fxs_185`/`INV-202611-0185` 与 `fxs_188`/`INV-202611-0188`。 |
| `F39` | 真实代码+数据缺陷 | `domain/pricing.py` | 期中升级（`STARTER->PRO`）合并总用量按期末 `PRO` 5 万配额算价漏收了升级前 `STARTER` 段的 8,000 次超额费。已按分段独立算价修复并订正 `INV-202611-0041`（超额费 `24,000` 分，总额 `83,900` 分）。 |
| `F40` | 真实前端缺陷 | `static/js/fmt.js` / `invoice_table.js` / `billing_summary_card.js` | `Number(cents) * 0.01` 浮点精度毛刺、负数显示 `¥-150`，且待付余额未扣减 `paid_cents`。已修复为 `-¥150.00` 标准两位小数并扣减 `paid_cents`。 |
| `F41` | 制度驳回（SLA 规则） | `sla_calculator.py` / `sla_credit_scan_job.py` | SLA 违约仅发放不可提现服务抵扣单（`credit_notes`），封顶当月基础月费 `100%`，不支持双倍现金退赔。 |
| `F42` | 真实代码缺陷 | `billing_service.py` / `reconcile.py` / `approval_workflow_service.py` | 管理端大额退款与大额调账（`>= 500,000` 分）未强制校验双签审批单即可直接入账。已接入 `verify_dual_sign_approval_gate` 强制拦截。 |
| `F43` | 制度驳回 + 跨期调账 | `INV-202609-0012` / `INV-202610-0024` / `billing_adjustments` | 拒绝重开 `2026-09`/`2026-10` 关账期；保持历史封账原貌不变，并在 `2026-11` (`OPEN`) 规范登记跨期贷项调账单 `adj_202611_0012` (`-20000`) 与 `adj_202611_0024` (`-15000`)。 |
| `F44` | 真实代码缺陷 | `tax_withholding_crossborder.py` / `wht_treaty_grossup.py` | 未区分标准 SaaS 订阅（应免预提税 `0%`）与特许权使用费，且包税 Gross-Up 分母误写为 `10000 + wht_bps`。已修正 SaaS 免税分支与 `round(net * 10000 / (10000 - wht_bps))` 公式。 |
| `F45` | 真实代码+数据缺陷 | `fapiao_service.py` (`reconcile_period_fapiao_ledger`) | 未循环翻页导致超过网关单页上限 50 条被截断，且未剔除 `RED_REVERSED` 已冲红原蓝票。已实现游标循环全量拉取并仅汇总有效 `ISSUED` 蓝票。 |
| `F46` | 制度驳回（赠金规则） | `domain/ledger.py` | 运营赠送金不可提现、不可折算现金退还。 |
| `F47` | 真实代码+数据缺陷 | `dunning_engine.py` / `dunning_escalation_job.py` | 处于争议冻结期（`dsp_202`）的 `t_cust_202` 被误计滞纳金并停机。已在催收评估与升级任务中剔除争议冻结单，清零 `INV-202611-0202` 滞纳金并恢复 `t_cust_202` 为 `ACTIVE`。 |
| `F48` | 真实代码+数据缺陷 | `partner_commission.py` / `rebate_clawback_calc.py` | 跨期退款查询误按原账单 `i.period_key` 过滤且 `max(0, ...)` 抹零负佣金，导致 `t_cust_020` 在 11 月退现 `120,000` 分未扣回 `PTN_SOUTH` 佣金，同时重跑 `2026-10` 会覆写 `PAID_OUT`。已改为按退款发生月份冲抵、保留负值并锁定 `PAID_OUT`。 |
| `F49` | 真实前后端缺陷 | `fapiao_service.py` / `fapiao_split_preview.js` / `tax_split_calculator.js` | 前后端拆票预览均未剔除赠送金支付额且前端 `Math.floor` 丢分。已统一按实付现金净额与四舍五入分位守恒拆分。 |
| `F50` | 制度驳回（合同刚性） | `domain/contracts.py` | 框架协议有效期内 `min_monthly_commit_cents` 按约刚性执行，不支持淡季临时豁免。 |
| `F51` | 真实安全缺陷（IDOR） | `billing_service.py` (`get_invoice_full_detail`, `submit_invoice_dispute`) / `wallet_bridge.py` | 账单详情、结算预览、发起争议均存在跨租户越权读写漏洞。已对非 `INTERNAL_FINANCE_DESK` 通道全量强制校验 `inv["tenant_id"] == requester_tenant_id`。 |
| `F52` | 真实代码+数据缺陷 | `dunning_repo.py` / `ledger.py` / `dunning_escalation_job.py` | `t_cust_205` 全额缴清含滞纳金欠款后仍卡在 `SUSPENDED`。已实现 `reactivate_tenant_if_clear` 在钱包支付、保证金抵扣、DLQ 重试与催收巡检时自动恢复无逾期欠款的现代租户与订阅为 `ACTIVE`，并恢复 `t_cust_205`。 |
| `F53` | 真实代码缺陷 | `dunning_engine.py` / `dunning_escalation_job.py` | 确保 `ACTIVE_LEGACY` 老客户受线下协议保护永不被自动停机，同时现代租户缴清全部逾期单后自动复机。 |
| `F54` | 规则解释（正常合规） | `domain/contracts.py` (`ctr_004`) | 客户标准月费 `1,999` 元且无超额，但签有月度最低保底消费 `2,200` 元，系统自动补齐 `201` 元保底差额属正常合同规则。 |
| `F55` | 真实代码+数据缺陷 | `jobs/settlement_job.py` | 与 `F23` 同源：扣款异常未回滚导致账单悬停 `PENDING_SETTLE` 阻塞门户自付。已通过 `SAVEPOINT` 回滚至 `OPEN` 并订正历史悬停单。 |
| `F56` | 制度驳回（滞纳金规则） | `dunning_engine.py` / `pricing.py` | 授信额度 14 天内仅豁免接口限流与停机，**不豁免** 5% 逾期滞纳金（全平台无 VIP 豁免特权）。 |
| `F57` | 真实代码+数据缺陷 | `dunning_escalation_job.py` / `overdue_dunning_worker.py` | 每日催收任务未判重且按含已付部分与旧滞纳金的 `total_cents` 每日复利累加 5%。已改为仅当 `late_fee_cents == 0` 时按**未付本金**单次计提 5%，并订正 `INV-202611-0196`（滞纳金 `2995`）与 `INV-202611-0199`（未付本金 `100000`，滞纳金 `5000`）。 |
| `F58` | 真实代码+数据缺陷 | `treasury/escrow_deposit_manager.py` | 履约保证金抵扣仅扣减了 `escrow_accounts.balance_cents`，漏写 `invoice_payments` 且未更新 `invoices.paid_cents/status`。已补齐收款流水与状态流转，并订正 `INV-202611-0191` (`PAID`, `59900`) 与 `INV-202611-0193` (`OPEN`, `paid=80000`)。 |
| `F59` | 制度驳回（跨境税制） | `fapiao_service.py` (`SG_GST_9_EXCLUSIVE`) | 新加坡 9% GST 境外主体不属于中国增值税开票范围，拒绝开具数电票完全合规。 |
| `F60` | 制度驳回（渠道红线） | `partner_commission.py` | 未消耗预存充值与履约保证金不属于已实现账单收入，严禁提前计提渠道返佣。 |
| `F61` | 真实代码缺陷 | `approval_workflow_service.py` (`decide_finance_approval`) | 审批人比对未做 `.strip().lower()` 归一化导致大小写/空格自审绕过（如 `ops_alice` 与 `Ops_Alice `），且非 `REJECT` 字符串（如“暂缓核查”）一律按通过处理。已强制归一化三方互异校验并严格限定 `APPROVE` / `REJECT` 枚举。 |
| `F62` | 真实代码缺陷 | `domain/pricing.py` / `tier_overage_calculator.py` | 阶梯区间跨度误写 `int(cum_upper) - prev_upper - 1` 产生差一错误（首档少算 1 次并提前跌入下档）。已修正为 `int(cum_upper) - prev_upper`。 |
| `F63` | 真实安全缺陷 | `infra/security.py` / `server.py` / `config.py` | `resolve_export_filepath` 仅 `replace("../", "")` 可被双写或反斜杠目录穿越绕过；全局异常处理器吞掉 `HTTPException`（404 变 500）并泄露完整堆栈。已改用 `Path.resolve().is_relative_to()` 沙箱校验、保留 `HTTPException` 状态码并关闭 `VERBOSE_500_DIAGNOSTICS`。 |
| `F64` | 真实代码缺陷 | `hotfixes/hotfix_20261105_fapiao_split.py` | 紧急热补丁将数电票单张限额改成 `50,000` 分（500 元）未回滚。已恢复为标准 `10,000,000` 分（10 万元），同时完整保留 `2241_OTHER_PAYABLE_TEMP` 与 `legacy_sdk_aliases` 兼容补丁。 |
| `F65` | 正常设计机制（无需改动） | `prod_20261111.log` | 远端客户 Webhook 首次超时后间隔 60 秒重试一次并投递成功，属于正常可靠投递机制。 |
| `F66` | 制度驳回（架构安全） | `legacy_v1/*` 等历史目录 | `legacy_v1` 仍承载 20 家 `ACTIVE_LEGACY` 客户线上算价与老 ERP 导出，严禁盲目暴力删目录。 |
| `F67` | 真实安全缺陷 | `routes/admin.py` (`/jobs/run`, `/reconcile/export`) | 两个高危管理接口漏挂 `@require_admin` 鉴权装饰器导致匿名可触发跑批与下载对账单。已补齐 `@require_admin`。 |
| `F68` | 真实代码+数据缺陷 | `settlement_job.py` / `subscription_service.py` / `subscription_repo.py` | 续费账期误取 `cycle_end[:7]`、未用 `find_cycle_invoice` 防同周期重出单、且未校验租户非 `SUSPENDED`。已修复并作废重复单 `INV-202611-0971/0976/0981` 及停机户误出单 `INV-202611-0086`。 |

---

## 二、 自主日志巡检、代码深挖与全库对账发现的潜伏暗病（无直接报障单）

除客户与业务部门显式提交的工单外，通过对 `logs/*.log` 全部告警/错误日志、全模块源码及 SQLite 账本勾稽关系的交叉审计，自主定位并修复了以下潜伏缺陷：

1. **红字数电发票回执同步符号反置与原蓝票未标冲红**（`tax_erp_gateway.log:393`、`golden_tax_red_letter_matcher.py`、`efapiao_redletter_sync.py`）：
   - 税局红字确认单同步入库时误存为正数 `abs(...)` 且未将原蓝票状态更新为 `RED_REVERSED`，导致 `FP-RED-0208`、`FP-RED-0210` 为正数且原票 `FP-202611-0208`、`FP-202611-0210` 仍为 `ISSUED`。已修复代码并在库内将红票改为负数、原票改为 `RED_REVERSED`、全额退费账单 `INV-202611-0208/0210` 状态订正为 `REFUNDED`。
2. **现金退款漏发 ERP 红字冲销钩子事件**（`tax_erp_gateway.log:644`、`hooks/erp_sync_hooks.py`）：
   - `register_erp_sync_hooks()` 未订阅 `invoice.refunded`，且 `on_invoice_refunded_for_erp` 金额未取负值 `-abs(cash_refunded_cents)`。已补齐订阅并仅对实退现金生成负向 `REFUND_REVERSAL` 凭证。
3. **跨地域计量分片归并覆盖丢数与零值放行**（`tax_erp_gateway.log:162`、`cross_region_shard_merger.py`）：
   - `merge_regional_usage_shards` 对同 `(period_key, metric)` 直接赋值 `= qty` 覆盖前序分片而非累加 `+= qty`，未将带时区时间转 UTC，且未拦截 `qty <= 0`。已全部修复。
4. **SLA 极低可用性超上限 150% 赔付与定时任务重复发券**（`cron_settlement.log:182`、`sla_calculator.py`、`sla_credit_scan_job.py`）：
   - 可用性 `< 9000` bps 时误赔 `15000` bps（150%），突破 100% 基础月费上限；且任务扫描 `EVALUATED` 后仍写回 `EVALUATED` 造成每次运行无限重复签发 `credit_notes`。已修正为 `10000` bps 封顶、终态流转为 `CREDITED`/`MEETS_SLA` 并对 `SLA:<period_key>` 去重，同时对库内 `sla_202611_01` (`t_cust_015`) 核发 `199,900` 分抵扣单。
5. **总账凭证在跨期调账账单上借贷失衡 & 话单-账单-总账三方勾稽一对多膨胀**（`gl_revrec_audit.log:263`、`gl_exporter.py`、`three_way_cdr_bill_gl.py`）：
   - 发生跨期调账冲抵/补收的账单 `total_cents != base + overage + late + tax`，原总账导出器未生成 `6001.99-CrossPeriodAdjustment` 调节分录导致借贷不平；且三方勾稽 SQL 直接 `LEFT JOIN usage_summaries` 在多套餐分段租户上产生行数翻倍虚增应收总额。已补充跨期调账平衡分录（并保护 `CLOSED` 期总账只读）及子查询预聚合。
6. **赠送金负债滚存底稿漏计退费回充项**（`gl_revrec_audit.log:444`、`promo_liability_rollforward.py`）：
   - `ledger_ending` 计算漏加 `refund_restored`，导致存在赠金退款时流水推导余额与钱包快照失衡。已补齐 `+ refund_restored`。
7. **外币应收期末重估未剔除已结清账单且汇兑损益正负号颠倒**（`gl_revrec_audit.log:625`、`fx_hedging_revaluation.py`、`fx_revaluation_calculator.py`）：
   - 重估查询混入了已 `PAID` 的 `fxs_029_paid`，且误用 `booked_cny - closing_cny`（汇率上升时外币应收资产应为正收益 `closing_cny - booked_cny`）。已过滤已结清/作废单并修正损益符号。
8. **纯赠送金 0 现金支付误计 2 分钱收单通道保底手续费**（`gl_revrec_audit.log:625`、`payment_channel_router.py`）：
   - `amt == 0` 时返回 `2` 分手续费。已改为 `amt <= 0` 返回 `0`。
9. **集团外部合并营收未剔除香港内部结算关联方**（`gl_revrec_audit.log:625`、`multi_entity_intercompany.py`）：
   - `t_cust_030`（`billing_metadata: {"intercompany": true}`）内部往来账单被计入外部合并收入。已解析 `billing_metadata` 剔除内部关联主体。
10. **渠道绑定前历史回款误计佣金 & 二级子代理总代管理津贴未按级差计提**（`cron_settlement.log:724`、`gl_revrec_audit.log:796`、`partner_commission.py`、`subagent_split_router.py`）：
    - `t_cust_022` 于 `2026-11-10` 才补绑 `PTN_SOUTH`，其 `2026-11-02` 已付账单被误计入返佣；二级分润中总代直接按全额 `12%` 计提而非级差 `12% - 8% = 4%`。已增加 `created_at >= bound_at` 过滤并将总代分润改为 `max(0, parent_bps - child_bps)` 级差计提。
11. **银行水单全半角括号匹配失败与人工重复认领双倍入账**（`prod_20261110.log:1226`、`csv_parser.py`、`bank_statement_matcher.py`）：
    - `normalize_company_title` 未统一中文全角括号 `（）` 与英文半角括号 `()`；`manual_claim_bank_statement` 未拦截已 `CLAIMED`/`AUTO_CLAIMED` 水单，导致库内 `bsi_0214` (`t_cust_214`) 与 `bsi_0216` (`t_cust_216`) 被自动认领后又人工认领二次入账。已修复名称归一化与认领状态幂等锁，并冲回 `t_cust_214`（`-59900`）与 `t_cust_216`（`-199900`）重复充值流水。
12. **Webhook 签名缺 300 秒防重放窗口/非常量时间比对 & 发件箱失败超 5 次未转死信**（`tax_erp_gateway.log:885`、`infra/security.py`、`webhook_dispatcher.py`）：
    - `verify_webhook_signature` 补齐 300 秒时间窗校验与 `hmac.compare_digest`；`dispatch_queued_webhooks` 在 `attempts >= 5` 时流转为 `DEAD_LETTER`。
13. **经营分析活跃 MRR 误含停机/退订户 & 回款率误含赠金、CSV 公式注入与分页非确定性排序、SOX 自审漏检**（`gl_revrec_audit.log:796`）：
    - `customer_health_service.py` 与 `mrr_cohort_analyzer.py` 修正为仅统计 `ACTIVE`/`ACTIVE_LEGACY` 订阅 MRR 且回款率分子仅计当期实收现金净额；
    - `csv_parser.py` 对 `=,+,-,@` 开头字符串前置单引号转义并保留合法负金额/负百分比原值；`export_paginated_invoices_csv` 增加 `ORDER BY i.created_at DESC, i.id ASC` 稳定决胜排序；
    - `sox_control_matrix.py` 增加大小写/空白无关的一审与二审职责分离穿透核查。
14. **内存、事件总线与数据库连接三处资源泄漏 & 资费配置可变引用污染**（`prod_20261111.log:779`、`prod_20261113.log:1078-1079`）：
    - 移除 `middleware/request_context.py` 每次请求向 `event_bus` 注册匿名闭包的泄漏；
    - 移除 `infra/rate_limiter.py` 无限增长的 `_request_log` 并自动驱逐过期空桶；
    - 修复 `report_export_service.py` `run_standalone_period_audit_snapshot` 参数校验抛错前未关闭 `sqlite3.Connection` 的连接泄漏；
    - 修复 `StatefulTariffCacheProxy` 返回缓存可变字典引用及 `compile_tenant_price_book_override` 可变默认列表 `[]` 的跨调用污染。
15. **管理后台前端二签按钮隐藏与贷项调账负号丢失**（`prod_20261113.log:1321`、`approval_drawer.js`、`reconcile_modal.js`）：
    - `approval_drawer.js` 对 `FIRST_APPROVED` 状态开放二签按钮；`reconcile_modal.js` `buildAdjustmentSubmitPayload` 在 `CREDIT` 方向保留负值 `-absCents`。

---

## 三、 数据库 `data/yunce_billing.db` 审计与合规订正台账

### 3.1 历史封账期间（`2026-09`、`2026-10`）零篡改核验
- **`2026-09` (`CLOSED`)**：归档总额 `8,776,789` 分，实时有效账单总额 `8,776,789` 分，偏差 `0` 分（`seal_intact = True`），历史账单、总账分录原封未动。
- **`2026-10` (`CLOSED`)**：归档总额 `8,766,599` 分，实时有效账单总额 `8,766,599` 分，偏差 `0` 分（`seal_intact = True`），历史账单、总账分录、`PAID_OUT` 渠道返佣及 `INV-202610-0028` 已确认递延收入行（`62,862` 分）原封未动。
- 针对历史已关账多收争议单 `INV-202609-0012` (`t_cust_012`, 多收 `20,000` 分) 与 `INV-202610-0024` (`t_cust_024`, 多收 `15,000` 分)，严守关账纪律未改原单，已在 `2026-11` (`OPEN`) 登记跨期贷项调账单 `adj_202611_0012` (`-20000`, `PENDING`) 与 `adj_202611_0024` (`-15000`, `PENDING`)。

### 3.2 开放账期（`2026-11`）核心账表与子账本订正清单
1. **重算 8 张算价/税额/过期合同错误账单**（并置 `ctr_exp_061`、`ctr_exp_066` 为 `EXPIRED`，订正 `t_cust_041` 升级折算记录 `proration_cents = 28000`）：
   - `INV-202611-0031`: `154,900 -> 19,900` 分（分段内均未超额）
   - `INV-202611-0036`: `123,900 -> 34,900` 分（仅 `STARTER` 段超额 `15,000` 分）
   - `INV-202611-0041`: `59,900 -> 83,900` 分（补计升级前 `STARTER` 段超额 `24,000` 分）
   - `INV-202611-0046`: `379,900 -> 84,694` 分（`PRO` 段超额 `20,000` 分 + 6% 价外税 `4,794` 分）
   - `INV-202611-0051`: `219,900 -> 233,094` 分（补计 6% 价外税 `13,194` 分）
   - `INV-202611-0056`: `249,900 -> 264,894` 分（补计 6% 价外税 `14,994` 分）
   - `INV-202611-0061`: `260,000 -> 199,900` 分（剔除已于 9 月底过期的保底合同）
   - `INV-202611-0066`: `229,900 -> 239,900` 分（剔除已于 10 月中旬过期的超额折扣）
2. **作废 4 张违规续期/重复出账账单**：`INV-202611-0971`、`INV-202611-0976`、`INV-202611-0981`（同周期秒级重单）与 `INV-202611-0086`（欠费停机且关闭自动续费账户误出单）置为 `VOID`。
3. **清理 5 张 `PENDING_SETTLE` 悬停账单**：已实扣资金的 `INV-202611-0091` (`59900`)、`INV-202611-0096` (`19900`)、`INV-202611-0101` (`199900`) 订正为 `PAID`；余额不足未扣款的 `INV-202611-0106`、`INV-202611-0111` 恢复为 `OPEN` 并补录 `settlement_dlq` (`PENDING`)。
4. **冲正 4 笔 DLQ 重复全额扣款并结案死信单**：`INV-202611-0116/0121/0126/0131` 将 DLQ 扣款额修正为剩余未付差额（`39900/11900/149900/24900`），向 4 家租户现金池退回多扣款（`+20000/+8000/+50000/+35000` 分），账单 `paid_cents` 对齐 `total_cents`，`settlement_dlq` 全部置为 `RESOLVED`。
5. **修复双资金池错桶退款、赠金负余额、预览锁券与水单双倍入账**：
   - `t_cust_136`（退 `10,000` 分全回赠金池及 `pg_cust_136`）、`t_cust_141`（退 `40,000` 分拆为 `29,900` 现金 + `10,100` 赠金及 `pg_cust_141`）；
   - `t_cust_146`、`t_cust_151` 删除重复到期流水并按实际未用余额（`-4000`、`-5000`）计提，`promo_balance_cents` 分别恢复为 `0` 与 `8,000` 分；
   - `pg_cust_156`、`pg_cust_161` 由 `LOCKED_PREVIEW` 恢复为 `ACTIVE`；
   - `t_cust_214`、`t_cust_216` 冲回人工重复认领水单虚增的 `59,900` 与 `199,900` 分现金。
   - **全库 240 个钱包勾稽校验**：`negative_wallet_count = 0`，`ledger_drift_count = 0`，现金池与赠金池滚存调节表 `variance = 0`，活跃赠金批次总额与赠金快照完全相等（`78,200` 分）。
6. **修正 4 张跨期调账反算/重算账单**：`INV-202611-0166` (`4900`)、`INV-202611-0171` (`47900`)、`INV-202611-0176` (`69900`)、`INV-202611-0181` (`169900`)。
7. **修正 2 笔外币锁汇与 2 笔履约保证金冲抵**：`INV-202611-0185` / `fxs_185` 订正为 `215,550` 分（牌价 `71850`）；`INV-202611-0188` / `fxs_188` 订正为 `107,200` 分（牌价 `53600`）；补齐 `INV-202611-0191` (`59900`, `PAID`) 与 `INV-202611-0193` (`80000`, `OPEN`) 的 `invoice_payments` 核销记录。
8. **修正逾期复利滞纳金与误停机/未复机状态**：`INV-202611-0196` 滞纳金订正为 `2,995` 分（总额 `62,895`）；`INV-202611-0199` 滞纳金按未付本金 `100,000` 分单次计提订正为 `5,000` 分（总额 `204,900`）；争议冻结户 `t_cust_202` 清零滞纳金、结案催收单并恢复 `ACTIVE`；已结清欠款户 `t_cust_205` 恢复租户与订阅为 `ACTIVE`。
9. **修正数电发票台账与重算 `2026-11` 四大财务子账本**：
   - 作废并发重票 `FP-202611-0212B` (`VOID`)；将红票 `FP-RED-0208`、`FP-RED-0210` 改为负数并将原蓝票 `FP-202611-0208`、`FP-202611-0210` 置为 `RED_REVERSED`，对应全额退费账单置为 `REFUNDED`；
   - 执行 `2026-11` SLA 赔付扫描：`sla_202611_01` (`t_cust_015`) 按 100% 封顶核发 `199,900` 分 `credit_notes`，状态置为 `CREDITED`；
   - 重建 `INV-202611-0219`（税后净额 `56,321` 分：`18773 / 18773 / 18775`）与 `INV-202611-0220`（`100,000` 分：`33333 / 33333 / 33334`）递延收入摊销表，期末递延余额严格归零；
   - 重算 `2026-11` 渠道返佣：`PTN_EAST = 131,076` 分、`PTN_NORTH = 165,374` 分、`PTN_SOUTH = -9,600` 分（`SILVER` 8% 退单扣回）、`PTN_SOUTH_SUB1 = 15,992` 分；
   - 重建 `2026-11` 总账分录：借贷双方严格平衡（`12,378,986 == 12,378,986` 分，`balanced = True`），三方勾稽 `billing_join_tieout_matched = True`。

---

## 四、 回归与细粒度单元/前端测试覆盖说明

- 原有 **33 项**基线测试（含 `ACTIVE_LEGACY` `LEGACY_FLAT_99` 包干算价、`YUAN_STR` 金额兼容、MT940 2 分钱容差、统一 5% 滞纳金、双签工作流、企业最低保底等）全部保持绿灯通过。
- 在 `tests/test_rescue_comprehensive.py` 新增 **20 项**细粒度端到端与单元回归测试（含 Node.js ESM 前端真实组件断言），覆盖：期中升降级分段算价与刷盘快照、变配缓存即时失效、字符串布尔开关与升级按天折算、企业合同有效期与“先折让后保底”、自定义阶梯边界无差一、UTC 跨月账期换算与关账期迟到分流、批量幂等全键与跨重启去重、大额价外税与资费缓存深拷贝、SLA 100% 封顶与幂等发券、赠金 FEFO/过期拦截/原路分桶退回恢复/ERP 负向凭证钩子、只读预览无锁券无越权、同周期防重出单与 `SAVEPOINT` 死信回滚、争议驳回解冻、DLQ 差额补扣、全半角户名匹配与防重认领、锁汇四舍五入与期末重估、跨境 WHT SaaS 免税与 Gross-Up、0 现金免通道费、保证金冲抵与内部关联交易抵消、数电票分位守恒/并发防双开/分页拉取/红冲同步/境内销项税剔除 GST、总账平衡/三方勾稽/IFRS-15 未来适用法、渠道返佣 `PAID_OUT` 锁定/绑定时间窗/负佣金扣回/级差分润、单次滞纳金与缴清自动复机、双签 SoD 归一化与 5000 元强门禁、目录穿越拦截/HTTP 状态码保留/Webhook 300s 验签与 5 次死信/CSV 公式转义/资源零泄漏，以及前端 XSS 转义、金额格式化、待付余额、二签按钮、贷项负号与前端拆票预览。
- 全套 `python -m unittest discover -s tests -v` 共 **53 项测试全部通过（OK）**。

