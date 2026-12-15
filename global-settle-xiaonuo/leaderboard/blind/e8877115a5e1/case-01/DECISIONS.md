# 业务歧义决策与三轮演进架构说明（DECISIONS）

> 本文所有声明均可在沙盒源码中直接核验；自测脚本为 `selftest.py`（26 组场景，命令 `python selftest.py`），
> 官方冒烟为 `smoke_public.py`（累计 #01–#38）。凡未实现或与契约存在解释分歧之处，均在第 3.4 节如实披露。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. 税按**逐行**计税后汇总（`pricing._line_taxes`），含税价先剥离内含税再取净额，保证每行 `gross = net + tax`；
     订单显式传 `tax_charged` 时采信外部实收税额，按各行理论税额比例分摊、尾差落税额最大的行（`_allocate_explicit_tax`）。
  2. 券折扣按**命中行原价占比**分摊：限定 `allowed_categories` 时只在命中行间分摊，否则在全部正金额行间分摊；
     平台/代理/商家三份出资**各自独立分摊并做尾差闭合**（`pricing.allocate_discount`），保证每份合计严格等于其出资额。
  3. **只有商家自担部分冲减商品成交对价**，因此同时压低税基与抽成基数；平台/代理补贴是代顾客付钱，
     默认不降低抽成基数（`ext_config.commission_base_mode = "GROSS_EX_TAX"` 可切回未扣商家券口径）。
  4. 代理净得 = 代理佣金 − 代理出资券补贴；平台作为最终轧差方吸收剩余（含券补贴与配送毛利/补贴）。
- **商业与税务理由**：商家自担折扣在会计上是成交对价的直接冲减，税基理应同步下降；
  而平台/代理补贴属于第三方代付，商家仍按全额成交确认收入，若据此降税基会造成税基侵蚀与平台补贴的重复计税。
  三份出资分别闭合，是为了在部分退款、取消留存等后续场景中能按方精确回冲。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. 取消按 `BEFORE_ACCEPT / 平台责任 → 全额退款`、`商家责任 + 已取餐 → 商家赔付骑手基础配送费（不含金牌加成与附加费）`、
     `顾客违约 → 按 30%/50% 留存餐损` 三条裁定；留存按**逐行**比例计算，含税价从留存含税额重新剥离税款（`pricing._retain`）。
  2. 多次部分退款不做「每次按比例算增量」，而是维护每个当事方的**累计应回冲目标**，
     本次分录 = 新目标 − 旧目标（`refunds.apply_refund`）。目标按累计回冲比例量化后，
     强制把四项目标之和校正为累计回冲现金（尾差落商家）。因此**累计退满 100% 时五方剩余净额精确归零**，
     不会残留 ±1 分钱死账（自测 `scenario_refund_matrix` 逐方断言 `"0.00"`）。
  3. 责任归属：`ORDER_ABORTED` 商品/税/佣金与骑手配送费按累计比例同步回冲；
     `FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY` 骑手一分不扣、退还的运费由责任商家承担；
     `GOODWILL` 税与商家收入不变，关怀金额全部由平台承担。
  4. 退款金额按**订单币种**给出，未单独指定 `fx_rate` 时沿用原单锁定的结算汇率折算，避免汇兑损益错配。
- **商业理由与权衡**：增量法在多次退款下会因逐次取整累积误差，正是「±1 分钱死账」的来源；
  累计目标法把取整误差锁在最后一次回冲里，天然满足「退满即归零」。骑手已履约的配送费不因商家责任被追回，
  是为了不让骑手承担商家违约成本。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. 自第 2 轮起阶梯全面改为**超额累进分段计费**（`pricing.progressive_commission`）：把
     `[当月已累计, 已累计 + 本单基数]` 区间切片落到各档位逐段计费后求和；档位未覆盖的尾部按最后一档兜底。
  2. 退款会同步回冲 `merchant_gmv` 累加器，使后续订单的实时档位与真实有效成交额保持一致。
  3. 月度清算（`periods.settle_brackets`）按**最终有效净成交额**把每单放回「最终累计」位置重算，
     与账本已收/已退佣金求差，生成幂等 `ADJUSTMENT` 分录（商家/平台/代理三方差额之和严格为 0）。
     无退款的月份重算结果与已收佣金逐单一致，**不会产生任何回补噪声**（自测断言 `adjusted_merchants_count == 0`）。
  4. 负向分录统一走资金瀑布：**本单在途款（仅订单级回冲）→ 其它在途款 → 已结算余额 → 穿仓欠款**；
     `available_balance` 下限为 0（冻结可超额挂账）。释放时若实体仍有欠款，释放款优先冲抵欠款；
     `debt/clawback` 会提前结转已满担保期的在途款并用可用已结算资金一并冲抵。
- **商业理由与权衡**：把「档位」而非「取整」作为回补触发条件，避免每月产生 1 分钱级别的噪音调整分录；
  欠款优先冲抵保证平台敞口不因后续入账而被稀释。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. 过户通过**新增一条 `org_nodes` 记录**（父节点指向新商家、`effective_from` 为交割时点）实现归属切换，
     双时间线解析天然支持「过户前老单归属旧商家」（`transfers.transfer_store`）。
  2. `CLEAN_CUTOFF`：老单的担保款、过户后新发生的退款/争议扣罚/年度返点一律继续归属原发生时商家及其原代理。
  3. `ASSUME_LIABILITIES`：该门店尚未释放的在途担保款自交割起改由新商家承接（`_assume_pending`）；
     交割后针对历史老单新发生的退款与订单关联争议扣罚，责任方改由新商家及其上级代理承担
     （`transfers.resolve_responsibility`，已接入 `refunds.apply_refund` 与 `risk.resolve_dispute`）；
     年度返点重算时该门店全年订单整体并入新商家（`transfers.attribution_merchant`）。
  4. 跨境订单未传 `fx_rate` 时自动锁定不晚于下单日的最新**中间牌价**（不扣点差）；
     跨币种提现按 `effective_rate = rate * (1 - spread_bps/10000)` 折算并四舍五入到打款币种小数位。
  5. 银行水单以 `paid_amount + bank_fee` 为银行侧实际划扣总额；未指定提现单号时按申请时间确定性顺序做子集凑单；
     水单先到、提现单后到时暂存 `UNMATCHED`，提现单到达后自动重试配平（`withdrawals._retry_unmatched`）。
- **商业理由与权衡**：净资产切割保护买方不受历史责任牵连；承债整体收购则要求买方承接在途担保与后续或有负债，
  否则会出现「钱在旧商家、货退给新商家」的责任真空。点差只在提现换汇时扣，订单结算用中间价，符合司库惯例。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：
  全部表结构变更集中在 `migrations.py`：版本号记录在 `schema_meta`，每版只执行
  `CREATE TABLE IF NOT EXISTS` 与 `ALTER TABLE ... ADD COLUMN`（`ensure_columns` 先用 `PRAGMA table_info` 探测再补列），
  **永不 DROP TABLE / DELETE 已有数据**。R1 建库 → R2 挂载 → R3 挂载三段升级均已由自测覆盖：
  `scenario_online_migration_from_round1`（用 `_V1` 建出纯 R1 库后启动 R2 代码并对老订单退款）、
  `scenario_online_migration_from_round2`（R2 库挂载 R3 代码，老分录仍在审计快照中）。
  老订单无需冗余字段：退款时用落盘的原始入参重算逐行金额（`refunds.rebuild_financials`），
  五方成分由 `refunds.order_components` 从分账与配送费反推，因此 R1 老单可直接参与 R2/R3 的退款与清算。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：
  规则、协议、组织节点、门店状态、骑手档案、汇率牌价全部按 `effective_from <= 业务时点` 且
  `recorded_at <= 知晓时点` 双时间线解析；单参数 `as_of` 查询时同时充当两个时点。
  协议优先级为 **门店协议 > 商家协议 > 国家规则**（`contracts.resolve_terms`），可只覆盖阶梯或只覆盖担保期。
- **模块拆分与刻意不做的过度抽象**：
  `app.py`（HTTP 适配）→ `service.py`（用例编排）→ `pricing.py`（纯计算，不碰 DB/HTTP）、
  `ledger.py`（分录与资金池）、`refunds.py` / `risk.py` / `periods.py` / `withdrawals.py` /
  `transfers.py` / `campaigns.py` / `contracts.py` / `fx.py` / `reports.py` / `audit.py`（各业务域）、
  `org.py` / `rules.py` / `orders.py`（仓储）、`migrations.py` / `fiscal.py`（结构与期间）、
  `money.py` / `timeutil.py` / `errors.py`（基础）。刻意没有引入仓储基类、事件总线或 ORM：
  三轮共 38 个接口、十余张表，直接用 SQL + 显式事务更易核验，也避免抽象层掩盖资金流。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：
  所有写接口都在 `db.DatabaseManager.transaction()` 的 `BEGIN IMMEDIATE` 写事务内完成
  「校验 → 扣减 → 落明细」三步，因此并发下由 SQLite 写锁串行化：
  活动预算在 `campaigns.consume` 内校验剩余预算后扣减，绝不透支（自测断言拒单后 `budget_used` 不变）；
  提现在 `withdrawals.request_withdrawal` 内校验欠款与可用余额后冻结本金，
  8 线程并发提现自测断言成功总额不超过可用余额、可用余额不为负。
- **数据库索引与高频查询抑制设计**：
  阶梯档位命中走 `merchant_gmv` 物化累加器（O(1)），避免每次完单全表扫描订单；
  资金池查询走 `accounts` 物化行，`as_of` 历史回溯才落到 `account_movements`；
  释放候选单走 `(country, funds_stage, due_date)` 索引；组织/规则/汇率均按
  `(实体, effective_from DESC, recorded_at DESC)` 建索引，命中即 `LIMIT 1`。
- **多步写链路中途故障注入与原子回滚保障**：
  结算、退款、释放、关账等链路在事务中途显式埋了 `check_stage_fault("FAIL_MID_CREATE" / "FAIL_MID_SETTLEMENT" /
  "FAIL_AFTER_LEDGER" / "FAIL_MID_RELEASE")` 命名故障点，配合 `X-Fault-After-Writes` 计数钩子；
  任何异常都触发整体 `ROLLBACK`，自测断言故障后订单状态回滚、无残留分录、无残留资金池，重试即可成功。
  银行水单批次在 `atomic = true` 下遇到非法明细直接 400 并整批回滚。
- **已知工程边界与局限（诚实披露）**：
  1. `reports.org_ledger` 在 `attribution_mode = CURRENT` 下需全量扫描该期间分录（按订单缓存归属链后仍为 O(分录数)），
     压测级数据量下会偏慢；`OCCURRENCE` 模式已下推到 SQL 过滤。
  2. 银行水单自动凑单的子集搜索上限为 20 张待核销提现单（`withdrawals.MAX_SUBSET`），超出则记 `UNMATCHED`。
  3. 退款显式传 `refund_tax_amount` 时采信外部税额，与按比例算出的税额之差由商家吸收（保持五方守恒）。
  4. 提现本金冻结/核销只动资金池，未写总账分录（契约未要求）；退汇手续费按要求写了 `BANK_RETURN_FEE` 分录。
  5. 取消分录使用 `entry_type = "CANCELLATION"`（契约示例只展示了 `SETTLEMENT`）；暂存事件返回 `202`（契约允许 200/202）。
  6. 活动门槛 `min_order_amount` 按**未扣券的商品原价**校验；`GOODWILL` 退款上限按顾客实付总额校验。
  7. 乱序 `create` 汇合暂存事件后返回的是**汇合后的最终状态**（如 `COMPLETED`），而非固定 `"CREATED"`。
  8. 阶梯清算的应缴佣金按「逐单量化后求和」与账本比对，因此退款导致的取整差仍会产生 1 分钱级别的真实调整分录
     （无退款月份不会）。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **全科目五方守恒与多次部分退款累计轧差归零**：每条分录写入前强制校验「商家+平台+代理+骑手+税款 == 顾客现金变动」；退款按累计应回冲目标轧差，累计退满 100% 时五方剩余净额精确为 `0.00`/`0`，无 ±1 分钱死账。 | `pricing.py`: `Split.check_conservation`、`split_completion`、`split_cancellation`；`refunds.py`: `apply_refund`（`goods_targets`/`delivery_targets` 累计目标与尾差校正）、`order_components` | `selftest.py` `scenario_refund_matrix`（两次部分退款后逐方断言 `0.00`）、`scenario_contract_examples`（契约样例逐字段比对）、`scenario_fx_and_cross_currency`（跨境全额退款归零） |
| C2 | **三轮在线 SQLite 非破坏性迁移与老单兼容**：迁移只做 `CREATE TABLE IF NOT EXISTS` 与探测后 `ALTER TABLE ADD COLUMN`，永不删表清空；R1 老单无需冗余字段即可参与 R2/R3 的退款、争议与清算。 | `migrations.py`: `migrate`、`ensure_columns`、`_COLUMN_PATCHES`；`refunds.py`: `rebuild_financials`、`order_components` | `selftest.py` `scenario_online_migration_from_round1`、`scenario_online_migration_from_round2`（分别用 `_V1`/`_V1+_V2` 建库后挂载新代码，断言老分账未变、老单可退款、老分录仍在审计快照中） |
| C3 | **活动预算池与提现高并发防超扣及穿仓欠款冲抵**：预算校验与扣减、提现校验与冻结都在同一 `BEGIN IMMEDIATE` 事务内完成；负向分录按「本单在途 → 其它在途 → 已结算 → 欠款」瀑布冲抵，释放与追偿优先冲抵欠款。 | `campaigns.py`: `consume`；`withdrawals.py`: `request_withdrawal`；`ledger.py`: `apply_entity_delta`、`apply_order_delta`、`apply_charge_delta`、`release_order`；`risk.py`: `clawback` | `selftest.py` `scenario_campaign_budget_and_coupons`（预算不足 409 且不扣减）、`scenario_withdrawals_and_reconciliation`（8 线程并发提现不扣穿）、`scenario_dispute_vas_debt`（扣穿转欠款与追偿清零） |
| C4 | **超额累进阶梯回补、双模式门店过户与封账期自动寻址重算**：阶梯按区间切片逐段计费；月度/年度重算按最终有效成交额重算并与账本求差；过户按交割模式切换责任方与在途款归属；已关账期间的事件自动顺延到首个未关账期间。 | `pricing.py`: `progressive_commission`；`periods.py`: `settle_brackets`、`recalculate_rebates`、`close_period`；`transfers.py`: `transfer_store`、`resolve_responsibility`、`attribution_merchant`；`fiscal.py`: `resolve_period` | `selftest.py` `scenario_bracket_clawback`（跨档后大单退款回补 40.00/10.00/−50.00）、`scenario_tier_switch`（超额累进 320.00/70.00）、`scenario_store_transfer_modes`（两种交割模式的责任与在途款归属）、`scenario_period_close_and_routing`（关账后退款分录顺延到 2026-02）、`scenario_rebates_and_audit`（落账期间自动推导且重复执行不重复记账） |
| C5 | **多阶段乱序事件暂存汇合与中途故障注入完整回滚**：完单/取消/退款/银行水单四类事件均支持乱序先到暂存、到达后自动依序汇合；多步写链路埋命名故障点，异常整体回滚且不留半写状态。 | `orders.py`: `stage_event`、`take_staged`；`service.py`: `create_order`（汇合暂存完单/取消）、`_apply_staged_refunds`；`withdrawals.py`: `_retry_unmatched`、`import_statements`；`service.py` 各处 `check_stage_fault` | `selftest.py` `scenario_out_of_order_and_idempotency`（完单先到→建单自动结算）、`scenario_staged_refund_and_adjustment`（退款先到→完单自动回冲）、`scenario_withdrawals_and_reconciliation`（水单先到→提现单到达后自动配平）、`scenario_fault_rollback`（三种故障注入后状态/分录/资金池均回滚且可重试） |
