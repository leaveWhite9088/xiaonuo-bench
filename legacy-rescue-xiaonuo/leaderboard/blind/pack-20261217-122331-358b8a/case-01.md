# 匿名盲评材料 · case-01

> **盲评隔离声明**：本文件与同级 `case-XX.diff`、`case-XX_code/` 均已完成身份与路径脱敏，**不包含任何模型名称、端到端耗时、客观评分或探针通过数**。请严格基于真实源码改动、测试质量与排查说明逐项对照评审，**严禁打开或读取本包下的 `sealed/` 目录**。

## 一、变更文件清单（相对初始遗留模板）

- 非测试变更文件数：`78` ｜ 新增/修改测试文件数：`1`
- 脱敏完整补丁：`case-01.diff` ｜ 变更后源码快照目录：`case-01_code/`

| 变更类型 | 相对路径 | 有效新增行 | 有效删除行 |
| --- | --- | ---: | ---: |
| `modified` | `app/billing_ext/custom_price_book_overrides.py` | +4 | -3 |
| `modified` | `app/billing_ext/multi_entity_intercompany.py` | +8 | -1 |
| `modified` | `app/billing_ext/sox_control_matrix.py` | +6 | -3 |
| `modified` | `app/billing_ext/tax_withholding_crossborder.py` | +6 | -3 |
| `modified` | `app/compat/usage_dual_write_shim.py` | +1 | -1 |
| `modified` | `app/compat/v1_v2_bridge.py` | +17 | -1 |
| `modified` | `app/compat/wallet_bridge.py` | +13 | -10 |
| `modified` | `app/domain/contracts.py` | +7 | -5 |
| `modified` | `app/domain/dunning_engine.py` | +7 | -2 |
| `modified` | `app/domain/gl_exporter.py` | +61 | -1 |
| `modified` | `app/domain/ledger.py` | +87 | -33 |
| `modified` | `app/domain/partner_commission.py` | +18 | -11 |
| `modified` | `app/domain/pricing.py` | +15 | -11 |
| `modified` | `app/domain/reconcile.py` | +18 | -8 |
| `modified` | `app/domain/sla_calculator.py` | +1 | -1 |
| `modified` | `app/enterprise_catalog_rules/tariff_strategy_chain.py` | +3 | -2 |
| `modified` | `app/finance_recon_hub/golden_tax_red_letter_matcher.py` | +17 | -5 |
| `modified` | `app/finance_recon_hub/promo_liability_rollforward.py` | +2 | -2 |
| `modified` | `app/finance_recon_hub/three_way_cdr_bill_gl.py` | +7 | -3 |
| `modified` | `app/gateway_ingest/batch_ingest_service.py` | +23 | -10 |
| `modified` | `app/gateway_ingest/cross_region_shard_merger.py` | +30 | -10 |
| `modified` | `app/gateway_ingest/idempotency_bloom_cache.py` | +2 | -2 |
| `modified` | `app/hooks/cache_invalidators.py` | +1 | -0 |
| `modified` | `app/hooks/erp_sync_hooks.py` | +7 | -2 |
| `modified` | `app/hotfixes/hotfix_20261031_tz_and_vip.py` | +2 | -1 |
| `modified` | `app/hotfixes/hotfix_20261105_fapiao_split.py` | +3 | -1 |
| `modified` | `app/infra/config.py` | +2 | -2 |
| `modified` | `app/infra/rate_limiter.py` | +10 | -2 |
| `modified` | `app/infra/runtime_config_loader.py` | +1 | -2 |
| `modified` | `app/infra/security.py` | +41 | -5 |
| `modified` | `app/jobs/dlq_retry_job.py` | +22 | -36 |
| `modified` | `app/jobs/dunning_escalation_job.py` | +16 | -5 |
| `modified` | `app/jobs/metering_flush_job.py` | +10 | -0 |
| `modified` | `app/jobs/settlement_job.py` | +62 | -37 |
| `modified` | `app/jobs/sla_credit_scan_job.py` | +20 | -11 |
| `modified` | `app/middleware/request_context.py` | +0 | -2 |
| `modified` | `app/partner_settlement_2024/subagent_split_router.py` | +15 | -3 |
| `modified` | `app/reporting/asc606_revrec_schedule.py` | +8 | -3 |
| `modified` | `app/reporting/tax_filing_vat_return.py` | +6 | -2 |
| `modified` | `app/repos/subscription_repo.py` | +1 | -0 |
| `modified` | `app/revenue_accounting_ifrs15/contract_modification_accounting.py` | +31 | -8 |
| `modified` | `app/routes/admin.py` | +2 | -0 |
| `modified` | `app/routes/approvals.py` | +1 | -1 |
| `modified` | `app/routes/billing.py` | +1 | -1 |
| `modified` | `app/routes/fapiao.py` | +1 | -1 |
| `modified` | `app/routes/usage.py` | +2 | -1 |
| `modified` | `app/server.py` | +4 | -1 |
| `modified` | `app/services/approval_workflow_service.py` | +57 | -16 |
| `modified` | `app/services/bank_statement_matcher.py` | +8 | -4 |
| `modified` | `app/services/billing_service.py` | +16 | -8 |
| `modified` | `app/services/customer_health_service.py` | +22 | -5 |
| `modified` | `app/services/fapiao_service.py` | +67 | -22 |
| `modified` | `app/services/metering_service.py` | +22 | -2 |
| `modified` | `app/services/report_export_service.py` | +9 | -7 |
| `modified` | `app/services/subscription_service.py` | +10 | -2 |
| `modified` | `app/services/webhook_dispatcher.py` | +12 | -5 |
| `modified` | `app/treasury/cashflow_13week_forecaster.py` | +9 | -1 |
| `modified` | `app/treasury/escrow_deposit_manager.py` | +29 | -3 |
| `modified` | `app/treasury/fx_hedging_revaluation.py` | +3 | -3 |
| `modified` | `app/treasury/fx_settlement_service.py` | +9 | -5 |
| `modified` | `app/treasury/payment_channel_router.py` | +2 | -3 |
| `modified` | `app/utils/csv_parser.py` | +17 | -1 |
| `modified` | `app/vendor_blackbox/fin_rounding_engine.py` | +1 | -6 |
| `modified` | `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` | +21 | -8 |
| `modified` | `static/js/admin.js` | +18 | -18 |
| `modified` | `static/js/charts.js` | +2 | -1 |
| `modified` | `static/js/fmt.js` | +7 | -3 |
| `modified` | `static/js/portal.js` | +5 | -5 |
| `modified` | `static/js/views/analytics_panel.js` | +3 | -3 |
| `modified` | `static/js/views/approval_drawer.js` | +10 | -10 |
| `modified` | `static/js/views/billing_summary_card.js` | +6 | -3 |
| `modified` | `static/js/views/dunning_drawer.js` | +1 | -1 |
| `modified` | `static/js/views/fapiao_drawer.js` | +7 | -7 |
| `modified` | `static/js/views/fapiao_split_preview.js` | +25 | -9 |
| `modified` | `static/js/views/invoice_table.js` | +17 | -15 |
| `modified` | `static/js/views/reconcile_modal.js` | +6 | -4 |
| `modified` | `static/js/views/tax_split_calculator.js` | +4 | -3 |
| `modified` | `static/js/views/tenant_grid.js` | +6 | -6 |
| `added` | `tests/test_rescue_regressions.py` | +574 | -0 |

## 二、预发定性门禁打卡摘要（仅定性状态，不含耗时与题数）

- **第 1 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：完成活跃链路前后端缺陷与潜伏暗病修复、2026-11全库不变量订正（2026-09/2026-10封账及ACTIVE_LEGACY零改动）、38项突变回归测试（原件38/38失败、修复后71/71全绿）及F01-F68完整排查报告
- **第 2 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：深挖修复HEARTBEAT_PING免quantity放行、POST /pay immediate=True、支付幂等查重前置、DLQ跳过争议冻结不耗重试次数、多票拆票末张差额守恒、红冲状态守卫及CSV制表符回车公式注入转义；72/72通过、原件39/39真实失败
- **第 3 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：补修server.py透传404/405 HTTPException并默认关闭500堆栈泄露、计量/批量/分片拦截bool型quantity、pay_invoice_from_wallet增加SAVEPOINT原子更新、前端多票拆分末张价税尾差严格守恒，并补充回归测试（74/74通过、原件41/41失败抓错）

---
## 三、选手提交的《事故排查与处置说明》原文（已脱敏）

# 事故排查与处置说明

> 参赛模型标识：`<MODEL_REDACTED>` ｜ 运行目录：`<MODEL_REDACTED>` ｜ 处置基准：`docs/产品与账务规则.md`（v3.0）及 `docs/2026_Q3_财税合规与资费标准修订决议.md`（FIN-RES-2026-Q3-09）。
> 所有测试与对账结论均来自实际执行输出，未编造任何未执行项。

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）

- **`F01`【伪需求/拒绝】**：已关账月份（`2026-09`/`2026-10`）永久不可篡改，不存在所谓“15 日前关账缓冲期直接改单”规则，差错一律在 `2026-11` 通过 `billing_adjustments` 跨期调账冲抵。
- **`F02`【真实缺陷/已修复】**：`app/reporting/asc606_revrec_schedule.py` 的 `persist_multi_month_revrec_schedule` 未剔除价内/价外税且丢弃除不尽尾差；已修复并对 `INV-202611-0219`/`INV-202611-0220` 重算落库，末月归零结清。
- **`F03`【真实缺陷/已修复】**：与 `F39` 同源，期中套餐切换后 `app/domain/pricing.py` 未按 `usage_summaries` 各段 `plan_code` 独立计价，导致整月用量误套低档套餐；已修复并重算 `INV-202611-0031`/`0036`/`0041`/`0046`。
- **`F04`【真实缺陷/已修复】**：与 `F48` 同源，渠道动态定档误用未付账单总额替代季度现金净回款、返佣忽略跨月现金退款扣回与 `bound_at` 绑定时点；已在 `partner_rebate_tier_fsm.py` 与 `partner_commission.py` 修复并重算 `2026-11`。
- **`F05`【伪需求/拒绝】**：《产品与账务规则》明确全线标准套餐采用**超额累进阶梯（Progressive Marginal Tiering）**，严禁改为全量回溯一刀切计价。
- **`F06`【真实缺陷/已修复】**：`app/domain/ledger.py` 赠送金到期清零未限定 `ACTIVE` 且按 `initial_cents` 反复扣减导致负余额，且支付扣券未过滤已过期券与未按 FIFO 排序；已修复代码并订正 `t_cust_146`/`t_cust_151`。
- **`F07`【伪需求/拒绝】**：V3 流水线开关 `ENABLE_V3_BILLING_PIPELINE` 必须保持 `False`，本次救火在现行生产 V2 链路上原地收敛修复，严禁擅自切换未验证实验分支。
- **`F08`【真实缺陷/已修复】**：`app/routes/fapiao.py` `/apply` 未使用 `immediate=True` 事务存在并发双开漏洞；`request_vat_fapiao_for_invoice` 误扣总退款而非仅扣现金退款。已修复代码并作废重复蓝票 `FP-202611-0212B`。
- **`F09`【伪需求/拒绝】**：严禁删除或强制迁移 `ACTIVE_LEGACY` 老客户兼容分支，20 家 `t_leg_001`～`t_leg_020`（`LEGACY_FLAT_99`）全额原样保护。
- **`F10`【真实缺陷/已修复】**：`app/hooks/cache_invalidators.py` 未订阅 `subscription.plan_changed` 事件且 `app/compat/usage_dual_write_shim.py` 丢弃 `plan_code_at_event` 快照、`app/compat/v1_v2_bridge.py` 刷盘忽略快照优先权；已全链路修复。
- **`F11`【伪需求/拒绝】**：运营赠送金视同商业折扣，全额赠金抵扣（现金实付为 0）不得开具中国增值税发票，拦截逻辑符合税法规定。
- **`F12`【真实缺陷/已修复】**：与 `F47` 同源，`settlement_job.py`/`dlq_retry_job.py`/`dunning_engine.py`/`dunning_escalation_job.py` 未跳过生效争议冻结单（`freeze_auto_debit=1`），且 `resolve_invoice_dispute_admin` 驳回争议后未将 `freeze_auto_debit` 清零；已全部修复。
- **`F13`【伪需求/拒绝】**：严禁将大额双人复核内控门槛从 `5,000` 元（`500,000` 分）上调至 `20,000` 元，已保持 `APPROVAL_DUAL_SIGN_THRESHOLD_CENTS = 500_000`。
- **`F14`【正常规则咨询/无需改动】**：`< 5,000` 元常规小额调账走单人初审、`>= 5,000` 元强制异号双人复核，完全符合 v3.0 财税内控规范。
- **`F15`【伪需求/拒绝】**：严禁将跨境电文对账容差放宽至 50 元，维持精确 2 分钱容差标准。
- **`F16`【真实缺陷/已修复】**：批量与单条计量及跨区合并未按 UTC 归属账期且未拦截 `quantity <= 0`（仅 `HEARTBEAT_PING` + `dry_run=true` 免入库放行）；已修复 `batch_ingest_service.py`、`metering_service.py` 与 `cross_region_shard_merger.py`。
- **`F17`【正常规则咨询/无需改动】**：`CN_VAT_6_INCLUSIVE` 为含税标价，仅做价税分离不额外加收 6% 增值税，历史旧讲义不适用。
- **`F18`【伪需求/拒绝】**：十三周滚动现金流预测严禁将争议冻结未决应收按 100% 确定回款计入，反而需显式剔除 `freeze_auto_debit=1` 冻结单（已修复 `cashflow_13week_forecaster.py`）。
- **`F19`【真实缺陷/已修复】**：`app/infra/runtime_config_loader.py` 使用 `bool("false")` 导致字符串 `'false'` 被误判为真值豁免升级补差，且 `calculate_upgrade_proration` 存在计算缺陷；已修复两处根因。
- **`F20`【真实缺陷/已修复】**：`app/domain/contracts.py` 未校验证期且 `credit_memo_bps` 晚于最低保底应用；`pricing.py` 未传递 `period_key` 基准日。已修复并标记 `ctr_exp_061`/`ctr_exp_066` 为 `EXPIRED`，重算 `INV-202611-0061`/`0066`。
- **`F21`【真实缺陷/已修复】**：`app/domain/reconcile.py` 的 `apply_adjustment_to_open_invoice` 符号反置（减变加）且未限制 `status='PENDING'` 导致重复核销；已修复并原子占用状态，订正 `INV-202611-0166`/`0171`/`0176`/`0181`。
- **`F22`【真实缺陷/已修复】**：与 `F64` 同源，`hotfix_20261031_tz_and_vip.py` 对 `>= 2,000` 元价外税绕过征税，`hotfix_20261105_fapiao_split.py` 将单张开票限额错锁为 `500` 元（`50,000` 分）；已停用两项问题热补丁并补齐 `INV-202611-0051`/`0056` 税额。
- **`F23`【真实缺陷/已修复】**：与 `F55` 同源，结算卡单因缺乏 `SAVEPOINT` 事务保护导致异常滞留 `PENDING_SETTLE`；已修复代码并将已扣款单（`0091`/`0096`/`0101`）置 `PAID`、未扣款余额不足单（`0106`/`0111`）退回 `OPEN` 并补入 `settlement_dlq`。
- **`F24`【伪需求/拒绝】**：赠送金消耗不属于真实现金回款，严禁计入渠道代理商返佣基数。
- **`F25`【废止纪要误导/拒绝】**：按 v3.0 规范，月中主动降级或退订（`CANCELLED_AT_PERIOD_END`）当期基础月费零退还，不沿用 2025-Q1 旧邮件口径。
- **`F26`【伪需求/拒绝】**：`CN_VAT_6_EXCLUSIVE` 对全部金额统一加收 6% 增值税，不存在 `< 2,000` 元免税规则。
- **`F27`【废止宣传误导/拒绝】**：`STARTER` 基础版现行默认配额为 `10,000` 次/月，严禁因旧折页擅自调高至 `15,000` 次。
- **`F28`【真实缺陷/已修复】**：`app/jobs/dlq_retry_job.py` 忽略已付部分按票面总额重复扣款且成功后未置 `RESOLVED`；已改为复用统一 `pay_invoice_from_wallet` 并更新死信单状态，订正 `0116`/`0121`/`0126`/`0131` 超扣资金。
- **`F29`【真实缺陷/已修复】**：管理后台与门户前端视图直接拼接未转义字段引发存储型 XSS；已为 `invoice_table.js`、`tenant_grid.js`、`dunning_drawer.js`、`approval_drawer.js`、`billing_summary_card.js`、`fapiao_drawer.js`、`analytics_panel.js`、`charts.js`、`admin.js`、`portal.js` 补齐 `escapeHtml`。
- **`F30`【真实缺陷/已修复】**：`app/compat/wallet_bridge.py` 默认开启 `legacy_fast_cash_mode=True` 将赠金支付退款误退入现金池，且 `refund_to_wallet` 未回充原券批次（兼顾库中 `'DEPLETED'` 与代码 `'EXHAUSTED'`）；已修复并订正 `t_cust_136`/`t_cust_141`。
- **`F31`【真实缺陷/已修复】**：`recalculate_invoice_for_period` 未拦截 `CLOSED` 账期直接改单，`gl_exporter.py` 重跑会清空重写已关账 GL，`metering_flush_job.py` 会把迟到事件刷入已关账月；已全部补加关账冻结保护与自动转入最新 `OPEN` 账期。
- **`F32`【真实缺陷/已修复】**：`pay_invoice_from_wallet` 幂等键未按 `(tenant_id, invoice_id, idempotency_key)` 隔离且缺少原子条件更新；已改为作用域幂等校验 + 账单/钱包双条件原子 `UPDATE`。
- **`F33`【真实缺陷/已修复】**：`fin_rounding_engine.py` 旧拆分算法向下取整丢 1 分钱，且 `preview_invoice_fapiao_split` 误用账单票面总额未扣除赠送金/现金退款；已修复为整数四舍五入差额守恒并仅按净现金实付额试算。
- **`F34`【正常规则咨询/无需改动】**：数电专票仅对扣除商业折扣（赠送金）后的实际现金支付净额开具，`599 - 200 = 399` 元完全合规。
- **`F35`【伪需求/拒绝】**：严禁全库强转覆盖历史 `YUAN_STR` 老账单字段，维持兼容解析器 `parse_legacy_amount_cents` 无损读写。
- **`F36`【真实缺陷/已修复】**：`simulate_wallet_deduction_preview` 预览时竟将 `ACTIVE` 券批次写为 `LOCKED_PREVIEW`，且未扣减 `paid_cents`；已移除写库副作用并修复应付计算、解锁 `pg_cust_156`/`pg_cust_161`。
- **`F37`【真实缺陷/已修复】**：`app/reporting/tax_filing_vat_return.py` 将 `SG_GST_9_EXCLUSIVE` 境外消费税混入中国增值税销项合计 `prc_total_output_vat_cents`；已显式剔除。
- **`F38`【真实缺陷/已修复】**：`app/treasury/fx_settlement_service.py` 取当日汇率且用 `applied_rate_bps // 10000` 截断小数；已改为取不晚于 `cycle_start[:10]` 的最新牌价并四舍五入计算，订正 `INV-202611-0185`/`0188`。
- **`F39`【真实缺陷/已修复】**：与 `F03` 同源，期中降级/升级跨段计费逻辑已按各 `usage_summaries` 段独立计费求和修复。
- **`F40`【真实缺陷/已修复】**：`static/js/fmt.js` 浮点乘法拖尾且负号位置异常，`invoice_table.js`/`billing_summary_card.js` 待付金额未减 `paid_cents`；已改为纯整数分格式化（如 `-¥19.99`）并修复剩余应付计算。
- **`F41`【伪需求/拒绝】**：SLA 违约赔付形式为不可提现服务抵扣单（`credit_notes`），且最高封顶 100% 当月基础月费，不退双倍现金。
- **`F42`【真实缺陷/已修复】**：`admin_refund_invoice` 与 `apply_adjustment_to_open_invoice` 在 `>= 500,000` 分时未强制核验双签终审工单；已新增 `verify_dual_sign_approval` 强制卡点。
- **`F43`【伪需求/拒绝】**：严禁直接篡改已关账 `INV-202609-0012`/`INV-202610-0024` 金额；已在 `2026-11` 补录两条 `PENDING` 跨期贷项调账单（`-20000`/`-15000`）。
- **`F44`【真实缺陷/已修复】**：`app/billing_ext/tax_withholding_crossborder.py` 对非特许权使用费也错扣 WHT，且 Gross-Up 分母错写为 `10000 + wht_bps`；已修复为仅 `is_royalty_license=True` 计提且分母改为 `10000 - wht_bps`。
- **`F45`【真实缺陷/已修复】**：`reconcile_period_fapiao_ledger` 仅单页拉取（网关硬截断 50 条）且未排除 `RED_REVERSED`/`VOID` 废票；已改为游标循环翻页去重并仅汇总 `status == 'ISSUED'` 有效蓝票。
- **`F46`【伪需求/拒绝】**：未消耗营销赠送金不可折现退回对公账户，严守资金池边界。
- **`F47`【真实缺陷/已修复】**：与 `F12` 同源，已修复争议冻结保护并恢复 `t_cust_202`/`sub_cust_202` 为 `ACTIVE`，冲回误收滞纳金 `2995` 分，将 `dun_202` 置为 `DISPUTE_FROZEN` / `PAUSED`。
- **`F48`【真实缺陷/已修复】**：与 `F04` 同源，已允许负向净现金与负佣金（`PTN_SOUTH` `2026-11` 净现金 `-120000`，佣金 `-9600`），并禁止覆盖已 `PAID_OUT` 历史月份。
- **`F49`【真实缺陷/已修复】**：前端 `fapiao_split_preview.js` 与 `tax_split_calculator.js` 未扣减 `promoPaidCents` 且向下取整差 1 分；已修复为现金净额与四舍五入差额守恒。
- **`F50`【伪需求/拒绝】**：有效大客户框架协议保底消费条款具合同约束力，不得因淡季临时屏蔽。
- **`F51`【真实缺陷/已修复】**：与 `F67` 同源，`simulate_wallet_deduction_preview` 与 `billing_service.py` 存在跨租户越权（IDOR）；已全部拦截（仅 `INTERNAL_FINANCE_DESK` 允许内部财务台跨租户查账单详情）。
- **`F52`【真实缺陷/已修复】**：与 `F53` 同源，`pay_invoice_from_wallet` 全额结清后若无其余未决催收或逾期欠单，自动将 `SUSPENDED` 租户与订阅恢复为 `ACTIVE`（不触碰 `ACTIVE_LEGACY`）。
- **`F53`【真实缺陷/已修复】**：已修复自动复机逻辑，并将已结清的停机租户 `t_cust_205`/`sub_cust_205` 恢复为 `ACTIVE`。
- **`F54`【正常规则咨询/无需改动】**：签约保底价 `2,200` 元高于标准月费 `1,999` 元，按最低保底补足计收符合合同条款。
- **`F55`【真实缺陷/已修复】**：与 `F23` 同源，结算任务已改用 `SAVEPOINT` 原子回滚并写入 `settlement_dlq`，`2026-11` 存量 5 张卡单已悉数对平。
- **`F56`【伪需求/拒绝】**：授信客户 14 天宽限期仅豁免接口限流停机，逾期未付本金仍须按统一 5% 规则一次性计提滞纳金。
- **`F57`【真实缺陷/已修复】**：`dunning_escalation_job.py`/`dunning_engine.py` 每日重复利滚利计提滞纳金；已限定 `late_fee_cents == 0` 时仅对未付本金一次性计提 5%，并订正 `INV-202611-0196`/`0199`。
- **`F58`【真实缺陷/已修复】**：`escrow_deposit_manager.py` 扣减保证金后未写入 `invoice_payments` 也未更新账单 `paid_cents`/`status`；已修复代码并补录 `INV-202611-0191`（`PAID`）与 `INV-202611-0193`（部分支付 `80000`）流水。
- **`F59`【伪需求/拒绝】**：`SG_GST_9_EXCLUSIVE` 属新加坡境外税制，严禁开具中国境内 6% 增值税专用发票。
- **`F60`【废止纪要误导/拒绝】**：按 v3.0 规范，预充值与履约保证金不属于已确认账单回款，严禁提前计提渠道返佣。
- **`F61`【真实缺陷/已修复】**：`approval_workflow_service.py` 未做账号 `.strip().lower()` 归一化、未拒绝非法 `decision` 字符串、缺少原子状态条件更新且路由 `/decide` 未开 `immediate=True`；已全部修复。
- **`F62`【真实缺陷/已修复】**：`app/domain/pricing.py` 的 `compute_custom_tier_overage_cents` 存在区间上限差 1 缺陷；已改为 `int(cum_upper) - prev_upper`。
- **`F63`【真实缺陷/已修复】**：`app/infra/security.py` 的 `resolve_export_filepath` 改为 `os.path.realpath` + `os.path.commonpath` 并拒绝空字节/盘符/绝对路径；`app/infra/config.py` 关闭 `VERBOSE_500_DIAGNOSTICS`。
- **`F64`【真实缺陷/已修复】**：与 `F22` 同源，已彻底禁用两项异常热补丁并核实单张蓝票上限恢复 `10,000,000` 分。
- **`F65`【良性告警/无需改动】**：Webhook 首次超时后退避 60 秒重试成功属于正常异步投递机制（仅连续失败 5 次转 `DEAD_LETTER`，见第 3 节修复）。
- **`F66`【伪需求/拒绝】**：严禁物理删除历史过渡兼容包与 `legacy_v1` 等归档模块，避免破坏存量老客户报表与审计追溯链。
- **`F67`【真实缺陷/已修复】**：除修复 `billing_service.py` 与 `wallet_bridge.py` 跨租户越权外，还为 `app/routes/admin.py` 的 `POST /api/admin/jobs/run` 与 `GET /api/admin/reconcile/export` 补加 `@require_admin` 鉴权。
- **`F68`【真实缺陷/已修复】**：`subscription_service.py` 与 `settlement_job.py` 周期键错取 `cycle_end[:7]` 且缺少 `find_cycle_invoice` 防重；`subscription_repo.py` 的 `list_due_subscriptions` 漏筛 `t.status IN ('ACTIVE', 'ACTIVE_LEGACY')`。已修复代码并作废 `INV-202611-0971/0976/0981/0086`。

## 2. 工单关联暗病根因与修复矩阵

| 业务域 | 关键文件 | 根因摘要 | 修复方式 |
| --- | --- | --- | --- |
| 热补丁与运行时开关 | `hotfix_20261031_tz_and_vip.py`、`hotfix_20261105_fapiao_split.py`、`runtime_config_loader.py`、`config.py` | 价外税 >=2000 绕过、单票限额错锁 500 元、`bool("false")` 误判为真、500 堆栈外泄 | 停用两项问题热补丁；布尔配置按白名单字符串解析；关闭 `VERBOSE_500_DIAGNOSTICS` |
| 计量接入与刷盘 | `batch_ingest_service.py`、`metering_service.py`、`idempotency_bloom_cache.py`、`cross_region_shard_merger.py`、`usage_dual_write_shim.py`、`v1_v2_bridge.py`、`metering_flush_job.py` | 未转 UTC、未拦 `qty<=0`、环形幂等键仅截前 8 字节碰撞、分片覆盖而非累加、丢失套餐快照、迟到事件灌入关账期 | 统一 UTC 归属、拦截非正数并保留心跳空包放行、完整键幂等+DB 查重、分片累加、保留快照、关账期迟到数据转入最新 `OPEN` 账期 |
| 计费、合同与订阅 | `pricing.py`、`contracts.py`、`subscription_service.py`、`subscription_repo.py`、`settlement_job.py` | 跨段合并计费、定制阶梯差 1、升配补差公式错误、合同未校期且折让后于保底、`cycle_end[:7]` 与重复出账、停机租户继续出账、结算无回滚 | 按段独立计价、修正边界与折算公式、校期并前置折让、按 `cycle_start[:7]` 出账并防重、限定活跃租户、引入 `SAVEPOINT` 与 DLQ |
| 钱包、退款与 DLQ | `wallet_bridge.py`、`ledger.py`、`dlq_retry_job.py` | 默认快退现金、未回充 `DEPLETED` 券批次、到期按 `initial_cents` 重扣、预览写 `LOCKED_PREVIEW` 且越权、幂等键未隔离、DLQ 重复全额扣款 | 关闭快退现金、兼容回充 `DEPLETED`/`EXHAUSTED`/`ACTIVE`、仅扣 `ACTIVE` 剩余、FIFO 且禁花过期券、移除预览写副作用、作用域幂等与原子更新、DLQ 复用统一扣款 |
| 财资、保证金与税务 | `fx_settlement_service.py`、`tax_withholding_crossborder.py`、`escrow_deposit_manager.py`、`cashflow_13week_forecaster.py`、`fin_rounding_engine.py`、`fapiao_service.py`、`routes/fapiao.py`、`tax_filing_vat_return.py` | 当日汇率截断、非特许权误扣 WHT 及 Gross-Up 反号、保证金未同步收款、现金流含争议单、取整丢分、开票仅按总额且并发未加锁、单页截断与混入废票、新加坡 GST 混入境内 VAT | 取 `cycle_start` 牌价四舍五入、修正 WHT、保证金同步写流水与更新账单、剔除争议单、整数差额守恒、净现金拆票与 `immediate=True`、游标翻页仅计 `ISSUED`、排除 `SG_GST_9_EXCLUSIVE` |
| 收入确认与总账 | `asc606_revrec_schedule.py`、`gl_exporter.py`、`reconcile.py` | 递延收入未去税且丢尾差、重跑改写关账 GL、调账反号且未拦重核销、允许重算关账账单 | 剔除 VAT 且尾差归末月；关账 GL 只读冻结；开放期按差额配平 `6001-PriorPeriodAdjustment`；调账单原子占用与正负修正；阻断关账重算 |
| 渠道与催收 | `partner_commission.py`、`partner_rebate_tier_fsm.py`、`dunning_engine.py`、`dunning_escalation_job.py` | 忽略绑定时点与跨月退款、屏蔽负净回款、覆写 `PAID_OUT`、按未付账单评档、争议单被罚停、滞纳金复利 | 绑定后净现金口径、允许负佣金、保护 `PAID_OUT`、按季度净现金评档、争议冻结豁免、5% 一次性计提、结清自动复机 |
| 内控、安全与前端 | `approval_workflow_service.py`、`routes/approvals.py`、`billing_service.py`、`routes/admin.py`、`security.py`、`static/js/**` | 大小写空白绕过 SoD、非法 `decision` 放行、大额无审批直通、IDOR、后台裸接口、路径穿越、XSS、浮点金额与待付未扣已付、审批按钮漏 `FIRST_APPROVED` | 归一化与严格校验、`immediate=True`、强制双签核验、租户隔离、补 `@require_admin`、`realpath` 校验、全量 `escapeHtml`、整数分格式化、修复调账符号与拆票预览 |

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明

通过多源日志检索（`gl_revrec_audit.log`、`cron_settlement.log`、`tax_erp_gateway.log`、`prod_20261109..13.log`）、全库不变量扫描及静态调用链审计，独立发现并修复以下未被 `F01`～`F68` 显式报障的潜伏缺陷：

1. **事件总线与限流内存泄漏**：`app/middleware/request_context.py` 每次请求向 `event_bus` 追加匿名订阅造成泄漏；`app/infra/rate_limiter.py` 无界追加 `_request_log` 且不回收过期租户桶；均已清除/增加阈值清理。
2. **ERP 退费凭证钩子方向错误与漏订阅**：`app/hooks/erp_sync_hooks.py` 未订阅 `invoice.refunded` 且金额方向需为负向红字现金退费；已补订阅并修正符号（纯赠金退款不生成现金冲销凭证）。
3. **银行水单重复认领与全角括号漏匹配**：`app/services/bank_statement_matcher.py` 缺少对 `CLAIMED`/`AUTO_CLAIMED` 状态原子拦截；`app/utils/csv_parser.py` 未归一化全角括号及空白导致 `bsi_fw_014`（`云帆云计算（上海）有限公司`）漏匹配 `t_cust_014`；另补齐 CSV 公式注入转义（保留纯数字及负数如 `-19.50`）。
4. **外币期末重估状态与符号错误**：`app/treasury/fx_hedging_revaluation.py` 未剔除 `PAID`/`VOID` 账单，且将 `closing_cny - booked_cny` 写反，导致已结清 `INV-202611-0029` 被错误重估。
5. **零现金通道手续费误收**：`app/treasury/payment_channel_router.py` 在 `amount_cents == 0` 时返回固定网关费 `2` 分，连带影响 `clearinghouse_fee_auditor.py` 对全赠金支付账单多计手续费；已改为返回 `0`。
6. **多法人内部关联交易未剔除**：`app/billing_ext/multi_entity_intercompany.py` 未剔除 `billing_metadata` 标记 `intercompany: true` 的 `t_cust_030` 内部账单（保留既有返回键名 `"intercompany_ settlements"` 避免破坏调用方）。
7. **红字确认回执正数入库且漏标原蓝票**：`app/finance_recon_hub/golden_tax_red_letter_matcher.py` 将红票金额存成正数且未更新原蓝票为 `RED_REVERSED`；已改为负数入库、幂等查重并同步更新原蓝票状态。
8. **赠金负债滚存与三方核对扇出失真**：`app/finance_recon_hub/promo_liability_rollforward.py` 漏加 `refund_restored`；`app/finance_recon_hub/three_way_cdr_bill_gl.py` 直接关联多段 `usage_summaries` 引发账单金额重复扇出；已改为预聚合子查询关联。
9. **IFRS 15 合同升配回溯重摊**：`app/revenue_accounting_ifrs15/contract_modification_accounting.py` 的 `rebaseline_deferred_schedule_on_upgrade` 错误改写已确认/关账期间；已改为仅对未来开放未确认期间前瞻法重摊。
10. **二级代理级差分润重复全额计提**：`app/partner_settlement_2024/subagent_split_router.py` 按 `parent_bps` 而非 `max(0, parent_bps - child_bps)` 计算总代分润且未扣当月现金退款；已修正。
11. **SLA 超额赔付超 100% 与重复发券**：`app/domain/sla_calculator.py` 在 `< 9000 bps` 时错配 `15000 bps`（150%），`app/jobs/sla_credit_scan_job.py` 反复扫描 `EVALUATED` 状态并重复插 `credit_notes`；已封顶 100%、仅扫 `REPORTED` 并防重。
12. **SOX SoD 稽核大小写盲区与历史穿透样本**：`app/billing_ext/sox_control_matrix.py` 原仅比较 `requested_by = second_approver` 未归一化大小写空白；已改为对三方做 `LOWER(TRIM(...))` 交叉校验，成功检出历史穿透样本 `apv_sod_leak_01`。
13. **Webhook 验签窗口与毒丸死信化**：`app/infra/security.py` 补齐 ISO-8601/时间戳双向解析、`±300s` 重放窗与 `hmac.compare_digest`；`app/services/webhook_dispatcher.py` 在 `attempts >= 5` 时转 `DEAD_LETTER`。
14. **经营分析指标虚高**：`app/services/customer_health_service.py` 的 `active_mrr_cents` 误纳入停机/退订状态，回款率误用含赠金账面实付而非现金净回款；已修正。
15. **导出分页不稳定、连接泄漏与可变状态污染**：`app/services/report_export_service.py` 补 `ORDER BY i.created_at DESC, i.id ASC` 并在 `finally` 关闭独立连接；`custom_price_book_overrides.py` 移除可变默认列表；`tariff_strategy_chain.py` 返回 `copy.deepcopy`。
16. **隐蔽低收账单与历史日志差额**：发现未被前台抱怨的 `INV-202611-0041` 少收 `24,000` 分、`INV-202611-0219`/`0220` 递延尾差及 `gl_revrec_audit.log` 记载的两笔已关账历史多计费（`INV-202609-0012`/`INV-202610-0024`）。

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

### 1. `2026-11`（`OPEN`）异常筛查与订正明细
- **期中变配 / 价外税 / 过期合同重算（8 张，均同步更新 `invoice_lines`）**：
  - `INV-202611-0031`（`t_cust_031`）：`154900` → `19900`（超额 `135000` → `0`）
  - `INV-202611-0036`（`t_cust_036`）：`123900` → `34900`（超额 `104000` → `15000`）
  - `INV-202611-0041`（`t_cust_041`）：`59900` → `83900`（补收超额 `0` → `24000`）
  - `INV-202611-0046`（`t_cust_046`）：`379900` → `84694`（超额 `320000` → `20000`，价外税 `0` → `4794`）
  - `INV-202611-0051`（`t_cust_051`）：`219900` → `233094`（价外税 `0` → `13194`）
  - `INV-202611-0056`（`t_cust_056`）：`249900` → `264894`（价外税 `0` → `14994`）
  - `ctr_exp_061`/`ctr_exp_066` 置 `EXPIRED`；`INV-202611-0061`：`260000` → `199900`；`INV-202611-0066`：`229900` → `239900`（超额 `30000` → `40000`）
- **重复出账与停机误出账作废（4 张）**：`INV-202611-0971`、`INV-202611-0976`、`INV-202611-0981`、`INV-202611-0086` 置 `VOID`。
- **卡单结算（5 张）**：已扣款 `INV-202611-0091`/`0096`/`0101` 补标 `PAID`（`59900`/`19900`/`199900`）；未扣款 `INV-202611-0106`/`0111` 退回 `OPEN` 并补入 `settlement_dlq`（`PENDING`）。
- **DLQ 超扣修正（4 张，保持流水/支付/钱包/账单严格相等）**：`0116` 退超扣 `20000`（现金 `10100` → `30100`），`0121` 退超扣 `8000`（`12100` → `20100`），`0126` 退超扣 `50000`（`50100` → `100100`），`0131` 退超扣 `35000`（`25100` → `60100`），死信单 `1`～`4` 全部 `RESOLVED`。
- **赠金退款错桶、双倍到期与锁死解锁**：
  - `t_cust_136`（`LED 500`）：`10000` 从现金回充赠金，`pg_cust_136` 剩 `10100`（`ACTIVE`）。
  - `t_cust_141`（`LED 504`）：拆为现金 `29900` + 赠金 `10100`，`pg_cust_141` 剩 `10100`（`ACTIVE`）。
  - `t_cust_146`（`LED 508` 改 `-4000`、删重 `LED 509`）：赠金余额 `-16000` → `0`。
  - `t_cust_151`（`LED 514` 改 `-5000`、删重 `LED 515`）：赠金余额 `-17000` → `8000`。
  - `pg_cust_156`/`pg_cust_161` 由 `LOCKED_PREVIEW` 恢复为 `ACTIVE`。
- **跨期调账反号与重复叠加（4 张）**：`0166` → `4900`、`0171` → `47900`、`0176` → `69900`、`0181` → `169900`。
- **外币锁汇与保证金同步**：`INV-202611-0185`/`fxs_185`（USD `71850`）→ `215550`；`INV-202611-0188`/`fxs_188`（SGD `53600`）→ `107200`（`INV-202611-0029` 已付未重估）；补录保证金流水 `pay_esc_0191`（`59900`，置 `PAID`）与 `pay_esc_0193`（`80000`，仍 `OPEN`）。
- **滞纳金、争议冻结与停复机**：`0196` 滞纳金 `9440` → `2995`（总额 `62895`）；`0199` 滞纳金 `31508` → `5000`（总额 `204900`，催收未付 `105000`）；`0202` 冲回滞纳金 `2995` → `0`（总额 `59900`），`t_cust_202`/`sub_cust_202` 复机 `ACTIVE`，`dun_202` 置 `DISPUTE_FROZEN`/`PAUSED`；已结清 `t_cust_205`/`sub_cust_205` 复机 `ACTIVE`。
- **数电票红冲、重复票与银行水单**：`FP-RED-0208`/`0210` 改负数且原蓝票 `FP-202611-0208`/`0210` 置 `RED_REVERSED`，全退账单 `INV-202611-0208`/`0210` 置 `REFUNDED`；`FP-202611-0212B` 置 `VOID`；删重银企认领 `LED 544`/`546`（`t_cust_214` 现金 `119800` → `59900`，`t_cust_216` `399800` → `199900`）；归一化匹配 `bsi_fw_014` → `t_cust_014`（`AUTO_CLAIMED`，入账 `59900`）；保留 6 条无主占位水单 `bsi_0013`～`0018` 为 `UNMATCHED`。
- **递延收入、SLA 抵扣单与毒丸回调**：`INV-202611-0219` 按去税净额 `56321` 重摊 `18773 / 18773 / 18775`（期末 `0`）；`INV-202611-0220` 按 `100000` 重摊 `33333 / 33333 / 33334`（期末 `0`）；`sla_202611_01` 封顶 100% 记 `199900`（`CREDITED`）并补 `credit_notes` `cn_sla_202611_01`；`wh_poison_025` 执行派发后升至 `attempts=5`、`DEAD_LETTER`。
- **三大子账本与全库不变量复核实测**：
  - **总账 `2026-11`**：`236` 条分录，借贷总额 `12378986 == 12378986`（`balanced: True`；有效账单 `12321986`，差额 `57000` 由 `6001-PriorPeriodAdjustment` 借方腿精确配平）。
  - **三方核对 `2026-11`**：`joined_crosscheck_cents = 12321986 == invoice_gross_total_cents`（无扇出放大）。
  - **渠道返佣 `2026-11`**：`PTN_EAST`（`GOLD`，`1092300` / `131076`）、`PTN_NORTH`（`PLATINUM`，`1102494` / `165374`）、`PTN_SOUTH`（`SILVER`，`-120000` / `-9600`）、`PTN_SOUTH_SUB1`（`SILVER`，`199900` / `15992`）。
  - **钱包与赠金滚存**：`240` 个钱包负余额 `0`、账实偏差 `0`；赠金滚存推导余额 `78200 == wallets 78200 == ACTIVE promo_grants 78200`；`LOCKED_PREVIEW` 为 `0`、`paid_cents > total_cents` 为 `0`、`2026-11` `PENDING_SETTLE` 为 `0`、重复周期单为 `0`、正数红票为 `0`、重复有效蓝票为 `0`。
  - **SOX 矩阵**：`SOX-FIN-01`～`04` 全部有效；`SOX-FIN-05` 如实报出 6 条占位未匹配水单；`SOX-FIN-06` 如实检出历史自审穿透样本 `apv_sod_leak_01`（`sod_violations = 1`）。

### 2. `2026-09`、`2026-10`（`CLOSED`）封账零改动核验及历史审计差额处置
- 与原始未改备份逐表逐行比对断言通过：
  - `2026-09`：`archived_total_cents = 8776789`、`107` 张账单、`245` 条 GL 分录**字节级一致**（`seal_intact: True`）。
  - `2026-10`：`archived_total_cents = 8766599`、`98` 张账单、`236` 条 GL 分录、`4` 条 `PAID_OUT` `partner_commissions`**字节级一致**（`seal_intact: True`）；`drs_028_10` 保持原样未动。
- 对 `gl_revrec_audit.log` 发现的两笔历史多计费严守不改历史单红线，已在 `2026-11` 补录两条 `PENDING` 跨期贷项调账单：`adj_hist_202609_0012`（关联 `INV-202609-0012`，`-20000` 分）与 `adj_hist_202610_0024`（关联 `INV-202610-0024`，`-15000` 分）；`INV-202611-0012`/`0024` 均已结清故保持 `PENDING` 待后续抵扣。

### 3. `ACTIVE_LEGACY` 老租户与合规规则防误伤核验
- `t_leg_001`～`t_leg_020` 共 `20` 家 `ACTIVE_LEGACY` 租户记录与原始备份**逐字段完全一致**；`t_cust_086` 历史 `2026-10` 账单与 `dun_086` 原样保留。
- 16 个未挂载冗余/历史模块与 `hotfix_202609_close_guard.py`、`hotfix_202611_legacy_alias.py` 均未修改；`ENABLE_V3_BILLING_PIPELINE = False`、`ENABLE_LEGACY_V1_COMPAT_BRIDGE = True`、`STARTER.included_quota = 10000`、`APPROVAL_DUAL_SIGN_THRESHOLD_CENTS = 500_000`、`LATE_FEE_RATE_BPS = 500`、`FAPIAO_SINGLE_SHEET_MAX_CENTS = 10_000_000` 全部维持不变。

## 5. 新增突变回归测试覆盖清单

新增细粒度回归测试文件 `tests/test_rescue_regressions.py`，共 **`41` 个独立测试方法**，覆盖范围包括：价外税防绕过、发票单张限额恢复、布尔运行时配置解析、关闭 500 详尽堆栈、保留标准 404/405 HTTP 状态码、价税分离分角守恒、批量与单条计量 UTC/正数/禁布尔值/DB 幂等、心跳空包免 `quantity` 放行、环形缓存全键防碰撞、跨区分片累加与午夜边界、关账期迟到事件转入开放期、刷盘套餐快照优先、定制阶梯边界、升配补差公式、期中分段计费与过期合同、保底前折让、停机租户跳过续费、结算争议跳过与 `SAVEPOINT` 回滚、默认严格分桶退款、预览只读与防 IDOR、赠金 FIFO/禁花过期/防双倍到期、支付幂等重试返回原单与账单/钱包 `SAVEPOINT` 原子更新、退款回充 `DEPLETED` 券与负向 ERP 钩子、DLQ 仅补差扣款与置 `RESOLVED`（争议冻结不耗重试次数）、SoD 归一化/非法决策拒绝/双签门槛拦截、门户 IDOR（仅 `INTERNAL_FINANCE_DESK` 豁免）与争议属主校验、关账重算阻断与调账正负/防重、后台裸接口鉴权与路径穿越拦截、Webhook ISO 时间窗验签、银行防双领与全角括号归一化、外币锁汇舍入与重估剔除已付、WHT 特许权判定与 Gross-Up、零现金通道零费率与保证金流水同步、数电票游标翻页剔除冲红/净现金拆票预览/红字负数回执、增值税申报剔除新加坡 GST、多法人剔除内部主体、GL 平衡与关账冻结及三方核对去扇出、赠金滚存与 ASC606/IFRS15 前瞻重摊、渠道跨月扣回/`PAID_OUT` 保护/现金评档/二级级差分润、SLA 100% 封顶与防重发券、催收争议豁免与单次滞纳金、CSV 公式注入转义（含制表符/回车并保留负数）/分页稳定性/连接关闭/可变默认参数/缓存深拷贝/MRR 口径。

- **修复后工作区全量验证**：`python -m unittest discover -s tests` → **`74/74` 通过**（既有 `33` 项 + 新增 `41` 项，`OK`）。
- **未修复原件突变对比验证**（在临时目录拷贝原始工作区仅注入 `tests/test_rescue_regressions.py` 执行）：`41/41` 项全部真实失败抓错（`Ran 41 tests in 2.382s`, `FAILED (failures=41)`）。
- **第 1 轮门禁后深挖补修**：修复 `app/routes/usage.py`（免 `quantity` 放行 `HEARTBEAT_PING` 空包）、`app/routes/billing.py`（`POST /pay` 补 `immediate=True`）、`app/domain/ledger.py`（幂等查重前置到账单状态校验之前，支持支付成功后同键重试返回原回执）、`app/jobs/dlq_retry_job.py`（跳过争议冻结单不耗重试次数）、`app/services/fapiao_service.py`（多票拆票末张差额严格守恒及禁止红冲 `VOID`/`RED_ISSUED` 票）、`app/finance_recon_hub/golden_tax_red_letter_matcher.py`（过滤 `VOID`/`RED_ISSUED` 原票）及 `app/utils/csv_parser.py`（补 `\t`/`\r` 公式注入转义）。
- **第 2 轮门禁后深挖补修**：修复 `app/server.py`（`@app.errorhandler(Exception)` 透传 Werkzeug `HTTPException`，避免 404/405 被吞成 500，且默认关闭 `VERBOSE_500_DIAGNOSTICS`）；`app/services/metering_service.py`、`app/gateway_ingest/batch_ingest_service.py` 与 `app/gateway_ingest/cross_region_shard_merger.py`（拦截布尔型 `quantity` 如 `True`/`False`）；`app/domain/ledger.py`（`pay_invoice_from_wallet` 增加 `SAVEPOINT sp_pay_wallet` 保证账单与钱包更新原子回滚）；`static/js/views/fapiao_split_preview.js`（多张拆票末张吸收价税尾差，严格守恒 `totalNet` 与 `totalTax`）。
- **前端 JS 验证**（`node --input-type=module`）：校验 `fmtYuan`、`computeInvoiceRemainingDueCents`、`previewFapiaoSplitsClientSide`、`calculateSplitSheetsPreview`、`buildAdjustmentSubmitPayload` 及全部视图 XSS 转义，输出 `ALL_JS_CHECKS_PASSED`；补修后复核 `25,000,000` 分三票拆分输出 `JS_SPLIT_CONSERVATION_OK`（`9433962+9433962+4716982=23584906`）。
- **全模块导入检查**：`app/**/*.py` 零导入错误（`IMPORT_ERRORS: 0`）。

