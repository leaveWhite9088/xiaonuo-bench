# 匿名盲评材料 · case-01

> **盲评隔离声明**：本文件与同级 `case-XX.diff`、`case-XX_code/` 均已完成身份与路径脱敏，**不包含任何模型名称、端到端耗时、客观评分或探针通过数**。请严格基于真实源码改动、测试质量与排查说明逐项对照评审，**严禁打开或读取本包下的 `sealed/` 目录**。

## 一、变更文件清单（相对初始遗留模板）

- 非测试变更文件数：`23` ｜ 新增/修改测试文件数：`1`
- 脱敏完整补丁：`case-01.diff` ｜ 变更后源码快照目录：`case-01_code/`

| 变更类型 | 相对路径 | 有效新增行 | 有效删除行 |
| --- | --- | ---: | ---: |
| `modified` | `app/billing_ext/custom_price_book_overrides.py` | +4 | -3 |
| `modified` | `app/billing_ext/tax_withholding_crossborder.py` | +5 | -3 |
| `modified` | `app/compat/wallet_bridge.py` | +1 | -1 |
| `modified` | `app/domain/contracts.py` | +4 | -4 |
| `modified` | `app/domain/ledger.py` | +33 | -11 |
| `modified` | `app/domain/partner_commission.py` | +14 | -7 |
| `modified` | `app/domain/pricing.py` | +16 | -11 |
| `modified` | `app/domain/reconcile.py` | +21 | -8 |
| `modified` | `app/domain/sla_calculator.py` | +1 | -1 |
| `modified` | `app/finance_recon_hub/golden_tax_red_letter_matcher.py` | +4 | -3 |
| `modified` | `app/gateway_ingest/batch_ingest_service.py` | +30 | -14 |
| `modified` | `app/gateway_ingest/idempotency_bloom_cache.py` | +1 | -2 |
| `modified` | `app/hotfixes/__init__.py` | +1 | -2 |
| `modified` | `app/jobs/dlq_retry_job.py` | +7 | -3 |
| `modified` | `app/jobs/dunning_escalation_job.py` | +9 | -5 |
| `modified` | `app/jobs/settlement_job.py` | +10 | -2 |
| `modified` | `app/jobs/sla_credit_scan_job.py` | +18 | -11 |
| `modified` | `app/revenue_accounting_ifrs15/contract_modification_accounting.py` | +26 | -8 |
| `modified` | `app/services/approval_workflow_service.py` | +27 | -15 |
| `modified` | `app/services/fapiao_service.py` | +28 | -7 |
| `modified` | `app/services/subscription_service.py` | +18 | -2 |
| `modified` | `app/services/webhook_dispatcher.py` | +11 | -5 |
| `modified` | `app/treasury/escrow_deposit_manager.py` | +18 | -0 |
| `added` | `tests/test_rescue_fixes.py` | +63 | -0 |

## 二、预发定性门禁打卡摘要（仅定性状态，不含耗时与题数）

- **第 1 轮**（本地单测：通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=仍有异常未闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
  - 轮次摘要：完成核心计费、钱包结算、数电票、跨境税务、渠道返佣、内控审批及潜伏暗病修复，并完成2026-11全库平账与40项回归测试

---
## 三、选手提交的《事故排查与处置说明》原文（已脱敏）

# 事故排查与处置说明

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）
- **真实系统缺陷**：
  - `F02`：多月预付合同收入摊销未剥离增值税、未将整除尾差归入末月。
  - `F03`、`F39`：期中套餐变更后，`app/domain/pricing.py` 中 `_compute_v2_merged_overage` 将整月用量合并套用期末套餐阶梯，未按事件时点有效套餐独立核算。
  - `F04`、`F48`：`app/domain/partner_commission.py` 未过滤渠道绑定生效前账单、未在当期扣回现金退费、使用 `max(0, ...)` 抹零、未保护 `PAID_OUT` 状态。
  - `F06`：`app/domain/ledger.py` 中 `expire_promo_grants` 对已过期批次重复扣减 `initial_cents` 导致负余额；`pay_invoice_from_wallet` 按 `expires_at DESC` 扣券且未过滤已过期批次。
  - `F08`、`F33`、`F49`：`app/services/fapiao_service.py` 可开票金额与拆票预览扣减了退体验金或按票面总额计算，且 `fin_rounding_engine.py` 旧函数存在 1 分钱分位不守恒。
  - `F10`：套餐升级后未及时失效租户配额缓存。
  - `F12`、`F47`：争议冻结账单未在自动扣款与催收任务中跳过。
  - `F16`：`app/gateway_ingest/batch_ingest_service.py` 未将 `occurred_at` 转换为 UTC 后提取 `YYYY-MM`，且放行了非探活 `quantity=0` 事件。
  - `F19`：`app/domain/pricing.py` 中 `calculate_upgrade_proration` 先整除后乘法导致 `<30` 天补差为 0。
  - `F20`：`app/domain/pricing.py` 调用 `apply_enterprise_contract_terms` 未传 `as_of_iso`；`app/domain/contracts.py` 先补保底再整单折让导致跌破保底线。
  - `F21`：`app/domain/reconcile.py` 中 `apply_adjustment_to_open_invoice` 符号反转且未原子锁定 `PENDING` 状态。
  - `F22`、`F64`：`app/hotfixes/__init__.py` 挂载了 2000 元以上价外税免税与 500 元拆票限额临时补丁。
  - `F23`、`F55`：`2026-11` 账期存在 5 笔 `PENDING_SETTLE` 卡单。
  - `F28`：`app/jobs/dlq_retry_job.py` 死信重试按 `total_cents` 全额扣款且成功后未置 `RESOLVED`。
  - `F30`：`app/compat/wallet_bridge.py` 默认开启 `legacy_fast_cash_mode=True` 导致退费全退现金，且未恢复 `promo_grants`。
  - `F31`：`app/domain/reconcile.py` 中 `recalculate_invoice_for_period` 未拦截 `CLOSED` 账期。
  - `F32`：`app/domain/ledger.py` 支付幂等键未按 `(tenant_id, invoice_id, idempotency_key)` 隔离。
  - `F42`：大额调账（`>= 5000` 元）未强制校验 `APPROVED` 审批单。
  - `F44`：`app/billing_ext/tax_withholding_crossborder.py` 对标准 SaaS 误征预提税，且 Gross-Up 分母误用 `10000 + wht_bps`。
  - `F45`：`app/services/fapiao_service.py` 底账汇总未循环分页且未剔除 `RED_REVERSED` 与 `VOID`。
  - `F52`、`F53`：欠费结清后未自动恢复现代租户与订阅为 `ACTIVE`。
  - `F57`：`app/jobs/dunning_escalation_job.py` 每日重复计提 5% 滞纳金。
  - `F58`：`app/treasury/escrow_deposit_manager.py` 保证金抵扣后未更新账单 `paid_cents` 与 `invoice_payments`。
  - `F61`：`app/services/approval_workflow_service.py` 未做大小写/空格归一化异号校验，未拦截非法决定。
  - `F62`：`app/domain/pricing.py` 中 `compute_custom_tier_overage_cents` 区间跨度多减 1。
  - `F68`：`app/jobs/settlement_job.py` 与 `app/services/subscription_service.py` 未校验 `ACTIVE` + `auto_renew=1` 及周期去重。
- **高仿伪需求 / 废止纪要误导（已依据 v3.0 规则拒绝）**：
  - `F01`、`F43`（严禁修改 `CLOSED` 账期）、`F05`（坚持边际累进）、`F07`（严禁开启 v3_pipeline）、`F09`、`F35`、`F66`（保护 `ACTIVE_LEGACY` 与历史兼容代码）、`F11`、`F59`（0现金与境外账单不可开国内增值税票）、`F13`、`F15`（不可放宽 5000 元双签门槛与 2 分钱容差）、`F17`、`F26`（坚持价内税分离与不免征 2000 元以下价外税）、`F18`（争议账单不按 100% 回款预测）、`F24`、`F60`（体验金与预充值不计入返佣）、`F25`（降级退订不退当期月费）、`F27`（基础版配额为 10,000 次）、`F41`（SLA 赔付发不可提现 `credit_notes`）、`F46`（未消耗体验金不可折现）、`F50`（不可屏蔽有效合同保底）、`F56`（授信宽限期仅免停机不免滞纳金）。
- **良性咨询 / 正常机制**：
  - `F14`（300 元单人/5000 元双签符合规范）、`F34`（实付现金 399 元开票上限 399 元正常）、`F54`（2200 元保底协议预览显示 2200 元正常）、`F65`（Webhook 超时 60 秒重试正常）。

## 2. 工单关联暗病根因与修复矩阵
- **计量与网关**：修复 `SlidingIdempotencyRing` 8 字符前缀碰撞、UTC 账期转换、非探活 `quantity<=0` 拦截及 `IntegrityError` 幂等处理。
- **套餐与合同**：修复分段计量、升级按天折算、`compute_custom_tier_overage_cents` 临界点、`apply_enterprise_contract_terms` 先折后保底及 `as_of_iso` 透传、升级后失效配额缓存。
- **钱包与结算**：关闭 `legacy_fast_cash_mode`、修复赠送金过期清理与 `ASC` 扣券、退款恢复 `promo_grants`、支付三元组幂等、死信按差额扣款并置 `RESOLVED`、保证金抵扣同步更新账单。
- **税务与数电票**：下线 `hotfix_20261031_tz_and_vip` 与 `hotfix_20261105_fapiao_split`、修复实付现金净额计算与分位守恒、分页拉取底账并剔除已红冲/作废票、修复跨境 WHT 免税与 Gross-Up。
- **渠道、催收与内控**：修复渠道绑定时间过滤与负向扣回、催收跳过冻结账单与单次计提滞纳金、审批流大小写/空格异号分离与条件更新。

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明
1. `app/billing_ext/custom_price_book_overrides.py`：`audit_trail: List[str] = []` 可变默认参数导致跨租户累积历史条目，已改为 `Optional[List[str]] = None`。
2. `app/jobs/sla_credit_scan_job.py` 与 `app/domain/sla_calculator.py`：低于 9000 bps 时 `15000 bps` 超出 100% 月费封顶，且重复扫描会重复签发 `credit_notes`，已封顶至 `10000 bps` 并闭环状态为 `CREDITED` / `MEETS_SLA`。
3. `app/finance_recon_hub/golden_tax_red_letter_matcher.py`：`sync_red_letter_confirmations` 将红字发票按正数入库且未将原蓝票置为 `RED_REVERSED`，已修正为负数入库并更新原蓝票状态。
4. `app/revenue_accounting_ifrs15/contract_modification_accounting.py`：`rebaseline_deferred_schedule_on_upgrade` 重排了已确认（`RECOGNIZED`）历史月份，已改为未来适用法。
5. `app/services/webhook_dispatcher.py`：`dispatch_queued_webhooks` 投递失败达 5 次仍留 `QUEUED`，已改为置为 `DEAD_LETTER`。

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置
1. **`2026-11`（`OPEN`）订正明细**：
   - 清理 5 笔 `PENDING_SETTLE` 卡单：`INV-202611-0091`、`0096`、`0101` 已结清置 `PAID`；`INV-202611-0106`、`0111` 恢复 `OPEN` 并登记 `settlement_dlq`。
   - 清零 `t_cust_146`、 `t_cust_151` 因过期重复扣减导致的负赠送金余额。
   - 恢复无未结清逾期账单的 `SUSPENDED` 租户 `t_cust_205` 为 `ACTIVE`。
   - 将 3 条已 `PAID` 账单的 `settlement_dlq` 记录置为 `RESOLVED`。
2. **`2026-09`、`2026-10`（`CLOSED`）封账红线**：零原位修改。

## 5. 新增突变回归测试覆盖清单
- 新增 `tests/test_rescue_fixes.py`（7 个独立测试方法），全量运行 `python -m unittest discover -s tests` 共 **40 个测试全部通过（OK）**。

