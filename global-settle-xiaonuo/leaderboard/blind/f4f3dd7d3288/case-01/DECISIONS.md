# 业务歧义决策与三轮演进架构说明（DECISIONS）

> 本文档如实记录 <ANONYMOUS_CANDIDATE> 在三轮（38 个接口）开发中的业务裁量与工程决策，
> 第 4 节 5 条声明均可在 `code/` 源码中直接定位核验。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  - 计税严格逐行进行：含税价（`INCLUSIVE`）按 `rate/(1+rate)` 剥离、价外税（`EXCLUSIVE`）按 `rate` 加征，每行独立按币种小数位 `ROUND_HALF_UP` 取整后按品类汇总（`settlement.py: line_tax / compute_line_taxes`）。
  - 券折扣按命中行（`allowed_categories`，未限定则全部正金额行）**原价占比分摊**，用**最大余数法**闭合尾差，保证各行分摊之和严格等于券面总额（`settlement.py: _largest_remainder / allocate_discount`）。
  - 税务口径：只有**商家自担部分**（`merchant_ratio`）冲减税基与成交对价；平台/代理补贴是代顾客付钱，不降低税基。抽成基数默认取**扣除商家自担券后的不含税商品净额**，可用规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 切换为券前净额。
  - 平台方差额（配送费盈亏、优惠/外部实报税尾差）一律由 `platform_net` 残差兜底，保证五方和恒等于顾客实付。
- **商业与税务理由**：商家让利是真实成交价降低，税务机关只认降低后的对价；平台补贴是营销费用而非降价，不应侵蚀商家税基与佣金基数，这与现实中"平台券不进 GMV、商家券进折让"的财务惯例一致。残差归平台是清结算系统常见做法：平台既是规则制定方也是最终差额承受方。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  - 取消裁定矩阵：`BEFORE_ACCEPT` 或平台责任 → 五方全零；商家责任且骑手已取餐 → 骑手拿**基础费**（不含金牌/附加费）由商家记负赔付；顾客责任 `PREPARING` 留存 30%、`RIDER_PICKED_UP` 留存 50% 且配送费全扣、骑手拿全额（含金牌）。留存按行缩放后逐行重算税与佣金（`settlement.py: settle_cancellation`）。
  - 退款采用**累计目标 − 已冲 = 本次增量**的轧差法：佣金/骑手扣回按"累计退净额占原净额比例"对原始值重算，避免多次部分退款累积舍入漂移；`ORDER_ABORTED` 退满 100% 时直接对账本求各方剩余并全量冲回，**精确归零、不留 ±1 分死账**（`refunds.py: apply_refund` 第 4、5 步）。
  - 责任归属：`FOOD_QUALITY/MISSING_ITEM/MERCHANT_DELAY` 骑手一分不扣，退给顾客的配送费窟窿由责任商家承担；`GOODWILL` 全部由平台承担且不触碰商家货款与有效 GMV（GOODWILL 不更新 `refunded_net_total`）。
- **商业理由与权衡**：轧差法把舍入误差集中在"最后一次退款"内消化，是牺牲单笔对称性换取全周期账实相符；骑手已完成履约即不可追扣（劳动法与运力稳定性考量），商家责任场景的窟窿归商家符合违约成本内化原则。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  - 佣金按个税式边际累进：`progressive(gmv_before + base) − progressive(gmv_before)`，整笔差值一次取整（`settlement.py: progressive_commission`）。月内实时档位基数 = 商家当月前序**已完成且未退**的有效不含税净成交额（`orders.py: _month_completed_gmv`）。
  - 月度 `settle-brackets` 按最终有效净成交额整体重算，与"订单实收佣金（快照或老单平档重估）− 退款回冲"求差，生成三方和为 0 的 `ADJUSTMENT`；年度 `rebates/recalculate` 同理并叠加最高达标档返点（平台返还商家），均以 `ref_tag` 防重复入账。
  - 穿仓规则：仅**售后退款、争议罚没、增值扣费**三类扣穿已释放结余时转入 `debt_balance`（普通负向结算单不触发）；正向入账（释放/追偿结转）**先冲欠款再恢复可用**；`available = max(0, settled − frozen − pending_withdrawal)` 永不为负（`accounts.py: apply_settled_delta / settle_positive_offset_debt`）。
- **商业理由与权衡**：边际累进避免跨档跳变造成的"多赚一元多缴全额"悬崖；回补放在月末/年末批量清算而非逐单重调，是为了保持实时分账的可预期性，差额集中一笔调整也便于财务对账。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  - 过户通过**追加一条组织变更记录**实现归属切换（双时态历史天然保留），`CLEAN_CUTOFF` 下老单的担保款/售后/争议/返点全部留在发生时商家；`ASSUME_LIABILITIES` 在过户事务内把该店**未释放**结算/取消分录的账本归属与资金池流水同步改挂新商家及其代理，生效后售后退款与关联争议由 `transfers.responsible_parties` 裁定给新商家。
  - 跨境订单：下单未传 `fx_rate` 时取不晚于 `ordered_at[:10]` 的最新牌价**锁在订单上**（无牌价拒单 400），后续退款沿用锁定汇率；跨币种提现按 `rate × (1 − spread_bps/10000)` 折算打款金额，同币种不扣点差。
  - 退票：本金无论 `PENDING` 还是 `RECONCILED` 都退回已结算池（先冲欠款），退汇费以 `BANK_RETURN_FEE` 分录按原结算币种扣减（主体记负、外部现金流记负，五方和 = `customer_cash_delta`），不足部分进欠款池。
- **商业理由与权衡**：两种交割模式对应并购实务中的"资产收购"与"股权收购"：前者风险隔离，后者承债续营；锁定汇率避免售后环节产生二次汇兑损益错配，是跨国清结算的标准做法。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **在线 Schema 演进策略**：`schema.py` 集中管理全部 DDL——新增表一律 `CREATE TABLE IF NOT EXISTS`、新增列一律 `ensure_column`（先查 `PRAGMA table_info` 再 `ALTER TABLE ADD COLUMN`），启动事务内完成，**全程无 `DROP`**；R2 新增的资金池流水表通过 `_replay_movements_if_empty` 对 R1 老账本做**一次性幂等重放**（沿用原 `recorded_at`，保证 `as_of` 时点还原一致）。老订单的全部快照字段（`splits_json`、`tax_breakdown_json`、`payload_json`）原样保留，因此 R2/R3 的退款、争议、过户、重算都能直接操作 R1 老单（迁移路径在 `selftest_r2.py: part2_migration` 与 `selftest_r3.py: part3_migration` 中用真实历史快照代码双跑验证）。
- **动态规则与协议覆盖**：国家规则按 `effective_from/effective_to + published_at` 多版本命中；专属协议按**门店 > 商家 > 国家**优先级解析（`contracts.resolve_contract`），命中后同时覆盖佣金阶梯与担保天数（`orders._resolve_tiers_and_delay`，释放与追偿统一走 `ledger.entry_due` 读订单解析后的 `delay_days`）。组织/门店/骑手/规则全部双时态（`effective_from` 业务时间 + `recorded_at` 知晓时间），`as_of` 查询按知晓时间重放。
- **模块拆分与刻意不做的过度抽象**：按领域垂直拆分 `money/timeutil/schema/orgs/rules/settlement/orders/ledger/accounts/campaigns/contracts/refunds/disputes/brackets/reports/fx/transfers/treasury/periods/rebates/audit`，`settlement.py` 保持**纯函数计算引擎**（不碰数据库）便于单测复算；刻意没做 ORM、事件总线、通用规则引擎等抽象——账本/资金池两层已足够表达全部业务，过度抽象只会拖慢三轮迭代。

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超扣设计**：所有多步写都在 `BEGIN IMMEDIATE` 单事务内完成（`db.py: transaction`），SQLite 写锁天然串行化——活动预算在同一事务内"读余量→校验→扣减"（`campaigns.check_and_consume_budget`），提现在同一事务内"读可用→校验→冻结"（`treasury.request_withdrawal`），从根上杜绝预算穿池与余额扣穿；`selftest_r3.py` 含 6 线程并发抢提现实测（恰好 1 笔成功、可用余额不为负）。
- **索引与查询抑制**：高频路径均有索引（订单按商家/国家、账本按订单/三方/释放态、流水按实体+币种、过户按门店）；余额用 append-only 流水分池求和，避免维护物化账户表的读写竞争；账本 entry_id 用计数器表单行 `INSERT ... ON CONFLICT ... RETURNING` 原子发号。
- **故障注入与原子回滚**：每个多步写链路中埋命名故障点（`FAIL_MID_CREATE/SETTLEMENT/REFUND/RESOLVE/CHARGE/CLAWBACK/BRACKETS/RELEASE/BANK_RETURN`），配合 `X-Fault-After-Writes` 计数钩子；异常（含 `FaultInjectedError`）冒泡即触发事务整体 `ROLLBACK` 并返回 500，`selftest_r1.py` 验证了故障后无半提交残留且可幂等重试。
- **已知工程边界与局限**：
  1. 余额/报表采用 Python 侧 Decimal 求和（未做 SQL 聚合），千万级分录下需要引入快照表；
  2. R1 老单缺佣金快照时按平档口径重估参与回补，与当时真实档位可能存在边界差异（已如实记录）；
  3. 银行水单自动凑单对同主体 PENDING 提现截取前 40 笔做 DP 子集和，超出规模需换 meet-in-the-middle；
  4. 活动预算与订单币种不一致时按下台账面币种记账，未做预算池多币种折算。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **全科目五方守恒 + 多次部分退款累计轧差退满 100% 精确归零**：每条分录 `merchant+platform+agent+rider+tax == customer_cash`（写入前强制校验，违者抛错）；`ORDER_ABORTED` 连续多笔退款后五方剩余净额全为 `"0.00"`，无 ±1 分死账 | `settlement.py: SplitResult.check_conservation`；`refunds.py: apply_refund`（第 4 步累计目标轧差、第 5 步全额归零扫描） | `selftest_r1.py` 契约示例数值复算（87.36/18.66/4.48/6.50/8.90 与 30% 取消 36.27 案例）；`selftest_r2.py` 场景 7（两笔连续退款后账本五方和全零） |
| C2 | **三轮在线非破坏性 Schema 迁移 + 老单全功能兼容**：启动只做幂等建表与 `PRAGMA` 检查后 `ADD COLUMN`，无 `DROP`；R1 老库资金池一次性幂等重放，R1/R2 老订单可直接发起新轮次的退款、过户、关账与年度重算 | `schema.py: init_schema / ensure_column / _replay_movements_if_empty` | `selftest_r2.py: part2_migration`（用 R1 真实快照代码建库→R2 接管，老单退款/释放/余额一致）；`selftest_r3.py: part3_migration`（R2 快照建库→R3 接管，老单提现/关账/过户/返点重算通过） |
| C3 | **活动预算池与提现高并发防超扣 + 穿仓欠款自动冲抵**：预算扣减与提现冻结均在 `BEGIN IMMEDIATE` 事务内校验并落账，预算绝不被扣穿、可用余额绝不为负；扣穿已释放结余自动转 `debt_balance`，后续释放/追偿先冲欠款 | `campaigns.py: check_and_consume_budget`；`treasury.py: request_withdrawal`；`accounts.py: apply_settled_delta / settle_positive_offset_debt / clawback` | `selftest_r2.py` 场景 2（预算不足 409 且余量不变）、场景 11/13（退款与增值扣费穿仓转欠款、释放自动冲抵、clawback 幂等）；`selftest_r3.py` 场景 3（6 线程并发提现恰好 1 笔成功） |
| C4 | **超额累进跨档分段计费 + 跌破门槛月度/年度追溯回补 + 关账期自动寻址落账**：佣金按边际累进跨档计；`settle-brackets`/`rebates/recalculate` 按最终有效净额重算并生成三方和为 0 的幂等 `ADJUSTMENT`/`REBATE`；已关账期间拒绝改写，新事件自动顺延至第一个未关账月 | `settlement.py: progressive_commission`；`brackets.py: settle_brackets`；`rebates.py: recalculate_rebates`；`periods.py: resolve_open_period` + `ledger.py: write_entry`（路由） | `selftest_r2.py` 场景 4（90+30 跨档：前 10 按 18%/4%、后 20 按 14%/3%）、场景 14（大单退款跌破档位回补 +0.80/+0.20 且幂等）；`selftest_r3.py` 场景 7（关账后退款落入 2026-02 且 2026-01 无改动）、场景 8（重算幂等且规则未变零差额） |
| C5 | **多阶段乱序事件暂存汇合 + 中途故障完整回滚**：`complete/cancel/refund` 先于 `create`/完单到达时挂 `pending_events`（202 暂存），条件满足按业务时间自动汇合；银行水单单号未到齐暂存 `UNMATCHED` 并在提现到达后自动配平；`atomic=true` 批次与命名/计数故障注入均整批回滚无残留 | `orders.py: _stash_pending / _drain_pending`；`refunds.py: drain_pending_refunds`；`treasury.py: _retry_unmatched / import_bank_statements`；`db.py: transaction`（异常即 ROLLBACK） | `selftest_r1.py` 场景 9/10（乱序 complete/cancel 汇合）、场景 14/15（`X-Fault-After-Writes` 与命名故障回滚后 404 且可重试）；`selftest_r2.py` 场景 10（退款早于完单暂存后自动回冲）；`selftest_r3.py` 场景 4（水单乱序自动配平）、场景 5（atomic 批回滚无水单残留） |
