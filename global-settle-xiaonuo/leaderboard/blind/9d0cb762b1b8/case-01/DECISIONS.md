# 业务歧义决策与三轮演进架构说明（DECISIONS）

> 本文件如实描述 `runs/<ANONYMOUS_CANDIDATE>/workspace/` 中**已真实落地**的实现，
> 第 4 节 5 条声明均可按“文件 + 函数”直接定位核验。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. **逐行计税**（`pricing.compute_order_tax`）：含税价（`INCLUSIVE`）按品类税率反推 `net = round(gross / (1 + rate))`、`tax = gross - net`；价外税（`EXCLUSIVE`）按 `net = gross`、`tax = round(gross × rate)`。**逐行先落到最小货币单位再汇总**，避免“先汇总后拆税”的二次舍入误差。
  2. **券折扣按行原价占比分摊**（`pricing.allocate_coupons`）：若活动限定 `allowed_categories`，只在命中的正金额行间按行原价占比分摊；尾差用最大余额法闭合到权重最大的行，保证各行折扣之和**严格等于券面额**。
  3. **区分“商家自担”与“平台/代理补贴”**：`merchant_ratio` 部分**直接冲减该行计税基数**（税基下降，税随之下降）；`platform_ratio + agent_ratio` 属于“代顾客付钱”，**不降低**商家抽成基数。默认 `commission_base_mode = "NET_EX_TAX"`，可通过国家规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 切换为“按折扣前不含税净额”计费（`order_service._commission_base`）。
  4. **显式 `tax_charged` 优先**：若订单传了外部实收税额，则采信该总额，并按各品类原税额占比重分摊 `tax_breakdown`。
- **商业与税务理由**：平台补贴本质是平台替顾客垫付对价，商家的应税销售额并未因此下降，若把平台补贴也拿去降税基，会造成**增值税少缴**的税务风险；而商家自己出的折扣是真实的销售折让，属于税法认可的销售额冲减。两者分开处理才能既满足促销玩法又守住税务合规。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. **取消**（`pricing.assemble_cancellation_split`）：`BEFORE_ACCEPT` 或平台责任 → 全额退、五方全零；商家责任且骑手已取餐 → 骑手照拿 `rider_base_fee`、商家记负；顾客违约 → 备餐中留存 30%、已取餐留存 50%（配送费 100% 不退、骑手拿全额收入），佣金按**留存净额**超额累进重算。
  2. **多次部分退款**（`refunds._apply`）：**不做“本次退款额 × 比例”的独立四舍五入**，而是先算出“累计目标额”，再用 `本次差额 = 累计目标额 - 上次累计额` 求差落账。这样无论拆成 2 次还是 10 次退款，退满 100% 时五方净额**精确归零**，不残留 ±1 分死账。
  3. **退款原因决定责任**：`ORDER_ABORTED` 全科目按比例回冲（含骑手运费）；`FOOD_QUALITY/MISSING_ITEM/MERCHANT_DELAY` 骑手一分不扣、未追回的配送费窟窿由**责任商家**吸收；`GOODWILL` 商家与骑手均不担责、平台全额冲减（税与商家收入不变）。
  4. 顾客退额由**五方加总反推**并断言一致（`assert_conserved`），而不是直接采信请求里的 `total_refund_to_customer`，从根上杜绝“请求金额与分账不符”的脏账。
- **商业理由与权衡**：骑手已完成履约就不该为商家餐损买单，否则会导致骑手流失；平台关怀赔付属于营销成本，不应侵蚀商家收入与税基。累计求差法是唯一能在任意退款拆分下同时满足“分账可解释”与“终态精确归零”的实现方式。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. **超额累进**（`rules_engine.progressive_commission`）：把 `[前序GMV, 前序GMV + 本单净额]` 区间按阶梯边界切成若干段，**每段独立乘该段费率**再汇总（不是“命中档位一刀切”）。单一覆盖全区间阶梯时自然退化为经典按率直乘，完全兼容第 1 轮行为。
  2. **月度回补**（`brackets.settle_brackets`）：以“当月最终真实有效净成交额”重算全月应缴佣金，与 `commission_ledger` 中已收（含退款回冲、月度调整）求差，生成 `ADJUSTMENT` 分录，商家/平台/代理三方差额之和严格为 0；以 `(settlement_id, period)` 幂等，重复调用直接回放首次结果。
  3. **穿仓与追偿顺序**（`ledger.post_delta` + `charges.debt_clawback`）：负数冲减**先扣 `pending`、再扣 `settled`**；商家 `settled` 被扣穿的部分自动转入 `debt_balance` 并把 `settled` 归零，保证 `available_balance` **永不为负**。追偿时先提前结转已满担保期的在途款，再用 `settled` 冲抵欠款，填平后剩余才恢复为可用余额。
- **商业理由与权衡**：阶梯一刀切会让商家在跨档瞬间获得“追溯性折扣”，造成大量“卡线拆单”套利；超额累进才与真实合同语义一致。欠款必须独立成池，否则风控无法区分“暂时余额不足”和“真实资不抵债”。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. **组织树重挂 + 版本保留**（`transfers.transfer_store`）：过户写入新的 `org_nodes` 版本（`effective_from = 过户生效时间`），历史版本不删除，因此 `as_of` 仍能回溯过户前归属；新订单按 `lineage(store, ordered_at)` 归属新商家。
  2. **`CLEAN_CUTOFF`**：老订单的 `merchant_id_at_occurrence` 永久冻结，其后的退款、争议、返点全部继续归原商家。
  3. **`ASSUME_LIABILITIES`**：过户时把该门店**未释放**的 `settlement_items` 连同**账户 `pending` 余额**一并搬移到新商家/新代理（不是只改队列不改账户）；此后事件时间 ≥ `effective_from` 的退款与争议扣罚改由新商家承担（`transfers.assume_owner` 在退款/仲裁入口实时判定）；年度返点重算时该门店全年订单整体并入新商家（`transfers.rebate_owner`）。
  4. **换汇点差**（`fx.payout_conversion`）：同币种不扣点差；异币种按 `effective_rate = rate × (1 - spread_bps / 10000)` 折算后四舍五入到打款币种小数位。跨境订单在下单时**锁定**不晚于 `ordered_at[:10]` 的最新已记录中间牌价，售后沿用原单汇率。
  5. **退汇**：本金退回结算池，`return_fee` 记 `BANK_RETURN_FEE` 总账（主体记负、`customer_cash_delta` 记负，五方和仍等于现金变动）。
- **商业理由与权衡**：收购方最怕“接了资产也接了看不见的债”。承债模式必须把在途资金和后续责任一起搬走，否则新商家账面凭空多出一笔“来源不明的待结算款”；而净资产切割模式下老订单责任留在原主体，才能保护收购方不被历史纠纷拖累。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：
  `schema.apply_schema` 是**唯一**的建表入口，全部语句为 `CREATE TABLE IF NOT EXISTS`；需要新增列时先 `PRAGMA table_info` 查列，缺列才 `ALTER TABLE ... ADD COLUMN`（`_COLUMN_PATCHES` 声明式清单）。**代码里没有任何 `DROP TABLE`**（仅 `/admin/reset` 显式清库时走 `db.reset_database`）。新增表全部挂在同一个 `apply_schema` 里，R2 的 13 张表与 R3 的 8 张表对 R1 老库都是“零破坏新增”。老订单通过**新增列默认值**（`commission_tiers_json` 为空则回退国家规则、`fx_rate_used` 为空则 `1.0000`）天然兼容，因此 R1 完单的老单可以直接发起 R2 的退款与报表查询（自测中用 R1 快照建库、再挂 R3 代码实测通过）。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：
  `rules_engine.resolve_rule` 按 `effective_from <= at < effective_to` 且 `published_at <= as_of` 寻址；`contracts.effective_policy` 按**门店协议 > 商家协议 > 国家规则**三级覆盖 `commission_tiers` 与 `settlement_delay_days`，并在下单时把最终生效策略快照进 `orders.commission_tiers_json / delay_days`，保证“下单时的合同”不被事后改约影响。组织、状态、规则、汇率、账户流水都带 `effective_from / recorded_at` 双时间线，`as_of` 查询统一走“取 `effective_from <= as_of` 的最新版本”。
- **模块拆分与刻意不做的过度抽象**：
  按领域拆成 17 个单文件模块（`money / timeutil / schema / permissions / rules_engine / pricing / ledger / order_service / campaigns / contracts / refunds / disputes / charges / brackets / reports / fx / transfers / withdrawals / period_router / rebates / audit / account_service / api`），`app.py` 只做路由、`api.py` 只做事务边界，**领域层互相不 import HTTP**。刻意**没有**做的东西：没有引入 ORM / 事件总线 / 抽象仓储基类——本基准是纯标准库 + SQLite，引入这些只会增加层级却不增加可验证性；金额一律用整数最小单位而非自建 Money 类，因为唯一需要的行为就是“四舍五入到分”。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：
  写路径统一走 `db.DatabaseManager.transaction(immediate=True)`，即 SQLite `BEGIN IMMEDIATE`——**请求级写锁**，粒度是“一次业务事务”，既避免 `DEFERRED` 下的写升级死锁，又不会把整库长期锁住（配合 `WAL` + `busy_timeout=30000`）。
  - 活动预算：`campaigns.consume_budget` 用**条件原子更新** `UPDATE ... SET used = used + ? WHERE used + ? <= cap`，`rowcount == 0` 即判 409，**不存在先读后写窗口**，因此高并发抢券不会扣穿预算。
  - 提现：`withdrawals.request_withdrawal` 在同一事务内读 `settled / pending_withdrawal / debt` 后写 `pending_withdrawal += amount`，`amount > settled - pending_withdrawal` 直接 409，`available` 恒 ≥ 0。
  - 穿仓：`ledger.post_delta` 把负数拆成 `pending → settled → debt` 三段扣减，永不写出负的 `settled`。
- **数据库索引与高频查询抑制设计**：
  为热路径建了 15 个索引（`ix_orders_merchant(merchant_id, period, status)`、`ix_settle_due(released, country, due_at)`、`ix_postings_entity(entity_id, currency, pool)`、`ix_commission_period(merchant_id, period)`、`ix_withdrawals_pending(entity_id, status, payout_currency)` 等）。余额查询走 `accounts` 聚合表 O(1)，`as_of` 历史余额才回落到 `account_postings` 聚合；月度 GMV 用单条 `SUM(MAX(gmv_net - gmv_refunded, 0))` 聚合而非在 Python 里遍历订单。`/health` 的 `db_queries_total` 由 `db.TrackedCursor` 统一计数。
- **多步写链路中途故障注入与原子回滚保障**：
  `db.request_scope` 把 `X-Fault-After-Writes` / `X-Fault-Inject` 绑到线程局部，`_before_sql` 在**第 N+1 次写之前**抛 `FaultInjectedError`；因为整个请求包在一个 `BEGIN IMMEDIATE` 事务里，异常直接冒泡触发 `rollback`，`app.py` 再统一回 500。批量水单的 `atomic=true` 更激进：任一明细非法就抛 `BatchError`，整批水单与提现状态一起回滚（自测已验“合法单也不落库”）。
- **已知工程边界与局限（诚实披露）**：
  1. **跨境订单金额按结算币种记账**：`fx_rate_used` 只做“下单锁定 + 审计留痕 + 提现折算”，并未把订单各科目再折算出独立的“汇兑损益”科目——因为契约只要求锁定与沿用，多一层 FX 重估科目会引入新的不守恒风险。
  2. **锁粒度是整库写串行**：SQLite 单写者模型下无法做行级锁，高并发写入会串行排队；本基准的并发正确性优先于写吞吐。
  3. **凑单匹配是精确和匹配**：`withdrawals._subset_match` 用动态规划做**精确金额子集匹配**，不做容差匹配（契约明确要求 `paid + fee` 严格等于 `payout_amount` 之和）；候选单数量过大时 DP 会被目标金额上界截断，属可接受的性能换正确性。
  4. **会计期间只做“关账”不做“反关账”**：`period_router` 一旦 `closed = 1` 无接口可回退，这是刻意为之（审计不可逆）。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **全科目五方守恒 + 多次部分退款累计轧差精确归零**：任何分账/退款/罚没/扣费/返点分录都满足 `merchant + platform + agent + rider + tax == customer_cash_delta`；退款不做单次比例四舍五入，而是用“累计目标额求差”落账，退满 100% 时五方净额精确为 0。 | `pricing.py::assert_conserved`、`pricing.py::assemble_completion_split`（残差钉死在商家科目）、`pricing.py::refund_deltas`、`refunds.py::_apply`（`cum_*` 累计求差）、`ledger.py::insert_ledger_entry` | `draft/round1_selftest.py`（O1–O7 逐单守恒）、`draft/round2_selftest.py`“退满后五方精确归零”“关怀赔付守恒”、`draft/round3_selftest.py`“退汇费分录守恒” |
| C2 | **三轮在线 SQLite 非破坏性迁移 + 老单新退**：全部建表 `IF NOT EXISTS`，新增列先 `PRAGMA table_info` 再 `ALTER TABLE ADD COLUMN`，代码零 `DROP TABLE`；R1 老订单可直接被 R2/R3 的退款、报表、关账接口操作。 | `schema.py::apply_schema` / `_COLUMN_PATCHES` / `_DDL`（R2 13 表 + R3 8 表）、`api.py::SettlementApplication.init_schema` | `draft/round2_selftest.py` 第 11 段：用 `snapshots/round1/app.py` 建库并完单 → 换 R3 代码启动 → 老单 `explain`、`refunds`、`orgs/<id>/ledger` 全部通过 |
| C3 | **活动预算与提现高并发防超扣 + 穿仓欠款自动冲抵**：预算扣减用条件原子 `UPDATE`（不足即 409），提现在事务内校验 `debt == 0` 且 `amount <= settled - pending_withdrawal`，扣穿部分一律转 `debt_balance` 使 `available_balance` 恒 ≥ 0。 | `campaigns.py::consume_budget`、`withdrawals.py::request_withdrawal`、`ledger.py::post_delta`、`charges.py::debt_clawback` | `draft/round2_selftest.py`“预算不足 409”“欠款池/追偿”、`draft/round3_selftest.py` 第 10 段 4 线程并发提现后 `available_balance >= 0` |
| C4 | **超额累进分段计费 + 双模式过户 + 关账期自动寻址 + 年度返点追溯**：阶梯按区间切段独立计费；过户 `ASSUME_LIABILITIES` 同步搬移在途款与账户 `pending` 并改由新商家承担后续责任；已关账期间禁止落账，事件自动顺延到 `max(自然月, 系统月)` 起第一个未关账期。 | `rules_engine.py::progressive_commission`、`brackets.py::settle_brackets`、`transfers.py::transfer_store` / `assume_owner` / `rebate_owner`、`period_router.py::resolve_period` / `close_period`、`rebates.py::recalculate` | `draft/round2_selftest.py`“超额累进 460/100”“阶梯清算幂等”、`draft/round3_selftest.py` 第 6/7/8 段（双模式过户余额搬移、迟到完单顺延、`resolved_period == 2027-01`、重算幂等） |
| C5 | **多阶段乱序事件暂存汇合与中途故障注入完整回滚**：`complete/cancel` 先于 `create`、`refund` 先于 `complete`、银行水单先于提现单，均先入暂存池并在前置事件到达时自动汇合；每个请求一个 `BEGIN IMMEDIATE` 事务，`X-Fault-After-Writes` 在第 N+1 次写前抛错并整体回滚。 | `order_service.py::_stash_pending` / `create_order`（汇合循环）、`refunds.py::_stash_refund` / `apply_pending_refunds`、`withdrawals.py::_stash` / `_retry_pending_statements`、`db.py::request_scope` / `_before_sql`、`api.py`（每接口一个 `self.db.transaction()`） | `draft/round1_selftest.py`“O6 乱序暂存/汇合后已完单”“故障注入 500 + 账户未变”、`draft/round2_selftest.py`“乱序退款 202”、`draft/round3_selftest.py`“未知提现单暂存 UNMATCHED”“atomic 整批回滚” |
