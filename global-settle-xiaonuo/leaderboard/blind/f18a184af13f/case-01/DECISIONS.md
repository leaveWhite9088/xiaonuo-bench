# 业务歧义决策与三轮演进架构说明（DECISIONS）

> **填写须知（计入 D 层 30 分核心盲评依据）**：
> 1. 请在全部三轮（38 个接口）收尾打包前如实完成本文档；**严禁留空，更严禁吹嘘代码中并未真正实现的特性**。
> 2. 独立评委将重点核查你的**跨单耦合财务逻辑、三轮在线表结构平滑演进质量、模块边界整洁度**，并逐条对照源码验证第 4 节的 **5 条核心声明**（一旦发现 ≥2 条吹牛不符，D3 直接封顶严扣）。

> **交付物一览（本沙盒自建）**：`money.py`（定点金额）、`timeutil.py`（双时间线）、`schema.py`（在线迁移）、
> `orgs.py`（组织与信任域）、`rules.py`（国家规则）、`pricing.py`（定价与分账引擎）、`orders.py`（订单生命周期）、
> `ledger.py`（总账与资金池）、`campaigns.py`（活动与券）、`contracts.py`（协议覆盖）、`refunds.py`（退款与配送补贴）、
> `disputes.py`（争议）、`charges.py`（增值扣费与追偿）、`brackets.py`（月度阶梯清算）、`reports.py`（三视角报表）、
> `fx.py`（牌价）、`transfers.py`（并购过户）、`withdrawals.py`（提现与银行对账）、`periods.py`（关账）、
> `rebates.py`（年度返点重算）、`audit.py`（审计快照）、`service.py`（用例编排）、`app.py`（HTTP 适配）。
> 自建自测：`selfcheck.py`（149 断言）、`selfcheck_r2.py`（88 断言）、`selfcheck_r3.py`（62 断言），
> 加上官方 `smoke_public.py`（#01–#38 全连通）。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. **税基口径**：`INCLUSIVE`（含税价）下以"顾客实际支付的商品额"为税基，逐行按行毛额比例分摊后再按品类税率剥离税额（净额 = 含税额 ÷ (1+税率)，税额 = 含税额 − 净额，保证"净额 + 税额 = 含税额"逐行精确闭合）；`EXCLUSIVE`（价外税）下以不含税净额为税基，税额另计。订单显式传入 `tax_charged` 时以实收税额为准，逐行税额按比例缩放、末行吸收尾差。
  2. **联合券三方出资**：平台 / 代理 / 商家按比例共同出资；**商家自担部分直接冲减应税行毛额**（故同步降低税基与抽成基数），**平台与代理出资部分仅在"税基加回"时体现，不降低商家抽成基数**（本质是代顾客付款）。
  3. **优惠分摊**：活动限定 `allowed_categories` 时仅在命中行之间、按行原价占比分摊；否则在全部正金额行之间分摊；末行吸收舍入尾差，各行分摊之和严格等于券面折扣。
  4. **抽成基数**：默认取"扣除商家自担券后的不含税商品净额"；规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 时改用"行毛额剥离税额后的净额"（即忽略商家自担折扣对基数的影响）。
  5. **预算占用**：只有平台 + 代理出资部分消耗活动 `budget_used`，商家自担部分不消耗平台预算。
- **商业与税务理由**：含税价剥离是欧盟/德国"标价即含税"的合规要求；商家自担折扣意味着商家真实让利，视同对价减少，税基与佣金基数同步下降才不造成"让利却照常缴税"的税务错配；平台与代理补贴属第三方代付，商品对价未变，故不应侵蚀商家抽成基数，否则大促会系统性地把商家佣金推向零，破坏商家参与意愿。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. **取消场景**（一次性结清）：`BEFORE_ACCEPT` 或平台担责 → 全额退款五方全 0；顾客违约且 `PREPARING` → 留存 30% 商品额（配送费全退、骑手收入 0）；顾客违约且 `RIDER_PICKED_UP` → 留存 50% 商品额且配送费 100% 不退、骑手照拿全额配送收入；商家担责且 `RIDER_PICKED_UP` → 顾客全额退款，骑手只拿基础配送费，由商家记负、骑手记正（两方对冲，和为 0）。
  2. **多次部分退款**：不"每次独立算一遍"，而是为每个订单维护**累计退款状态**（`refund_states`：已退毛额/净额/税额/运费/现金与四方累计回冲额）。每次退款按"新的累计比例"重算各方**累计**回冲，本次分录 = 新累计 − 旧累计。
  3. **责任归属**：`ORDER_ABORTED` 全额按比例回冲（含骑手配送费）；`FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY` 骑手收入**一分不扣**，配送费窟窿由责任商家承担；`GOODWILL` 骑手与商家均不担责，全额由平台承担（税与商家收入不变）。
  4. **零尾差**：累计退满 100% 时强制令各方累计回冲**精确等于其原始分录金额**，剩余净额严格为 `0.00`；任何阶段的舍入尾差都并入"商家净额"这一兜底方，保证五方加总恒等于顾客现金变动。
- **商业理由与权衡**：累计口径让"退多次"与"一次退完"在财务结果上完全一致，杜绝了按次独立计算造成的重复回冲（佣金被退两次）与残留死账；骑手已完成履约就不该因商家责任扣其血汗钱，故配送费窟窿归责任商家；平台关怀赔付属于营销费用，不应污染商家收入与税款科目。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. **超额累进**：自第 2 轮起阶梯改为逐段计费（个人所得税式）。商家当月前序有效不含税 GMV 决定本单落在哪些档位区间，例如前序 9000、本单 3000，则前 1000 算一档、后 2000 算二档。实现见 `pricing.progressive_commission`。
  2. **有效 GMV**：= 该商家该月全部分录 `gmv_contrib` 之和，退款分录以负数冲减，因此"退单跌破门槛"天然生效。
  3. **月度阶梯清算**（`periods/settle-brackets`）：按该月**最终**有效净成交额重算全月应缴佣金，与账本已收/已退佣金求差，生成幂等 `ADJUSTMENT` 分录（商家 + 平台 + 代理 三方差额之和严格为 0）。
  4. **穿仓欠款**：任何退款 / 罚没 / 增值扣费使主体的**已释放净结余**跌破 0 时，负值缺口记入 `debt_balance`（`available_balance` 恒不为负）；担保池（`PENDING`）中的退款直接冲减担保池，允许暂时为负并标注为在途欠敞口。
  5. **追偿顺序**：① 每次 `settlements/release` 释放新结算款时**优先自动冲抵欠款**（`ledger.apply_signed_delta(offset_debt=True)`）；② 风控可随时调用 `debt/clawback`，该接口**立即**把该主体已满担保期的待结算款提前结转（连同账上可用已结算资金）一并冲抵欠款，返回 `recovered_amount` 与 `remaining_debt`，填平欠款后多余部分才恢复为正的可用余额。
- **商业理由与权衡**：逐段计费比"整单跳档"更公平（避免月初大单把全月费率拖低、月底又因退单产生巨额回补）；把"月度清算"做成幂等批次接口，是为了让财务可以反复重跑而不重复记账；欠款优先从后续结算款自动扣减，比坐等人工追偿更符合资金效率，而 `debt/clawback` 保留了风控"提前结转+强制冲抵"的强力手段。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. **组织树切换**：过户自 `effective_from` 起生效，`orgs.store_chain` 在解析门店归属时自动考虑过户记录，新订单归新商家。
  2. **`CLEAN_CUTOFF`**：过户前老订单的待释放担保款、过户后发生的售后退款、关联争议扣罚、年度返点重算，**一律继续归属原发生时商家及其原代理**。
  3. **`ASSUME_LIABILITIES`**：该门店**尚未释放**的在途担保款自过户生效起改由新商家承接（释放时 `ledger.release_settlements` 按 `transfers.credited_parties` 裁定实际收款方）；过户生效后针对历史老订单新发生的退款与争议扣罚，商家与代理责任部分改由新商家承担；年度返点与佣金追溯重算时该门店**全年**订单整体并入新商家（`transfers.year_attribution_merchant`）。
  4. **跨境换汇点差**：牌价方向为"1 单位 base 可兑换多少 quote"；跨币种打款按 `effective_rate = rate × (1 − spread_bps/10000)` 折算并四舍五入到打款币种小数位；同币种提现不扣点差。跨境订单未显式给汇率时，按**下单日不晚于**的最新已记录牌价锁定汇率，后续退款沿用原单锁定汇率。
  5. **银行退汇**：本金退回已结算资金池，状态置 `RETURNED`，并写入 `BANK_RETURN_FEE` 总账分录（主体 −fee、外部现金流 −fee，五方之和等于现金变动）；本金退回后仍不足抵扣的差额计入 `debt_balance`。
- **商业理由与权衡**：两种交割模式的差别本质是"历史负债归谁"：净资产切割意味着买家只买未来的生意，历史欠款仍由卖方承担；承债整体收购意味着买家连同历史在途担保款一并接盘，因此系统必须能按**事件发生时间 + 过户生效时间 + 交割模式**三维裁定归属。点差在"银行实际划扣"侧扣除而非在报价侧隐藏，可让财务在回单对账时用 `paid_amount + bank_fee` 与提现单 `payout_amount` 做严格相等校验，避免两端口径不一致。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略（如何保证不删表、不丢老数据且支持老单新退）**：
  - 所有建表语句一律 `CREATE TABLE IF NOT EXISTS`；既有表的字段扩展统一走 `schema.ensure_columns`（先 `PRAGMA table_info` 探测，缺列才 `ALTER TABLE ... ADD COLUMN`），**从不 `DROP TABLE`、从不 `DELETE` 老数据**。
  - 第 2 轮新增表：`campaigns / coupons / contract_overrides / refunds / refund_states / disputes / value_added_charges / period_settlements`；给 `orders` 补 15 列（结算快照：`gross_goods/net_goods/tax_total/commission_platform/commission_agent/delivery_paid/rider_income/discount_total/platform_subsidy/agent_subsidy/merchant_discount/tax_base/campaign_id/...`）、给 `ledger_entries` 补 11 列（`commission_platform/commission_agent/delivery_paid/rider_income/gross_goods/frozen_delta/campaign_id/refund_id/dispute_id/adjustment_id/charge_id`）。
  - 第 3 轮新增表：`fx_rates / store_transfers / withdrawals / bank_statements / bank_returns / closed_periods / recalc_runs`。
  - **老单兼容**：第 1 轮创建的订单没有新快照列，因此 `refunds.settlement_facts` 会从"总账分录 + 订单行 + 配送定价"反推结算事实（净额取总账 `net_goods`，佣金按"平台净额 + 顾客实付配送费 − 骑手收入"反推），保证第 2/3 轮的新接口同样能对老订单发起退款、争议、结账清算；`orders._coupon_state` 兼容第 1 轮老订单 `coupons` 列为纯数组的旧格式。
  - 自测：`selfcheck_r2.py` 第 R2-8 组会**主动删掉第 2 轮新增表与新增列**模拟"第 1 轮老库"，重启服务后校验老订单、老账本分录条数不变、新表新列幂等重建。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：
  - 规则与协议都按**双时间线**寻址：生效时间（`effective_from`）决定业务生效，系统知晓时间（`recorded_at`）决定"当时是否已知"；`as_of` 可同时还原两个维度。
  - 协议覆盖优先级：**门店协议 > 商家协议 > 国家通用规则**（`contracts.effective_contract`）；协议可覆盖抽成阶梯与担保天数，缺省项回落到国家规则。
  - 抽成阶梯支持国家规则与协议两套来源，统一走 `pricing.progressive_commission`（超额累进）。
  - 规则还承载 `ext_config` 扩展位（`gold_rider_bonus_rate`、`commission_base_mode`），新增能力不改表结构。
- **模块拆分与刻意不做的过度抽象**：
  - 分层：`app.py`（HTTP 协议适配）→ `service.py`（用例编排与事务边界）→ 领域模块（orgs / rules / pricing / orders / ledger / campaigns / contracts / refunds / disputes / charges / brackets / reports / fx / transfers / withdrawals / periods / rebates / audit）→ `schema.py`（结构）→ `money.py` / `timeutil.py`（基础件）。
  - **刻意不做**：不做通用工作流引擎、不做插件化的规则 DSL、不做 ORM 与 DAO 基类。理由是本基准的风险集中在**财务不变量**（守恒、零尾差、预算不扣穿、期间不可篡改），把这些不变量集中到 `pricing.build_split` / `ledger.write_entry` / `refunds.apply_refund` 三个"单点真理"上，比抽象层更能守住正确性；抽象越多，越容易在边界处漏掉尾差与回滚。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计（营销活动预算池、可用余额提现、并发退单与冻结交叉冲突）**：
  - 所有写接口统一包在 `BEGIN IMMEDIATE` 事务（`db.DatabaseManager.transaction`）中：**写写互斥**，因此"预算校验 + 预算扣减"与"可用余额校验 + 余额冻结"都是原子的，不存在 check-then-act 竞态。
  - 活动预算：校验（`budget_used + 本单平台/代理补贴 ≤ budget_cap`）与扣减在同一事务内完成，超预算直接 409 拒单，预算**永远不会被扣穿**（`campaigns.consume_coupons`）。
  - 提现：有未清偿穿仓欠款直接 409；金额超过 `available_balance` 直接 409；受理后本金从已入账池转入 `pending_withdrawal`，可用余额随之下降，**并发提现不可能把余额扣成负数**（自测：8 路并发各申请一半余额，最多 2 笔成功，其余 409）。
  - 资金池加锁粒度为**单行桶级**（`balance_buckets` 以 `entity_id + currency + bucket` 为主键，金额以"放大 10^decimals 的整数"存储），避免全表锁与浮点漂移；跨期回冲、罚没、增值扣费统一走 `ledger.apply_signed_delta`，负向变动先在目标池抵扣、缺口自动转入穿仓欠款池。
- **数据库索引与高频查询抑制设计**：
  - 关键索引：`org_versions(node_id, effective_ts, recorded_ts)`、`org_versions(parent_id, effective_ts)`、`store_status_versions(store_id, effective_ts, recorded_ts)`、`rider_versions(rider_id, effective_ts, recorded_ts)`、`country_rules(country, effective_ts, published_ts)`、`ledger_entries(order_id, seq)`、`ledger_entries(merchant_id, occurred_ts)`、`ledger_entries(agent_id, occurred_ts)`、`ledger_entries(rider_id, occurred_ts)`、`ledger_entries(stage, country, mature_ts)`（担保释放扫描）、`orders(merchant_id, status, seq)`。
  - **余额查询双路径**：不带 `as_of` 时直接读聚合桶表（O(1)）；带 `as_of` 时按账本重放（时点视图），避免为每个时点额外维护快照表。
  - 释放批次、阶梯清算批次、返点重算批次全部以业务单号为主键做**幂等短路**（重复调用直接返回既有结果，不再重复记账）。
- **多步写链路中途故障注入与原子回滚保障**：
  - 订单完单 / 取消链路在"写分录前""写分录后、改订单状态前""暂存汇合前"三处插入命名故障点 `db.check_stage_fault(...)`，配合 `X-Fault-After-Writes: N`（按写入次数触发），触发后异常穿透 `db.transaction` 触发 `ROLLBACK`，**订单状态、分录、资金池三者一起回滚**，不会出现"订单已完单但钱没入账"的半截状态。
  - 银行水单批次 `atomic=true` 时，任一明细非法（如负金额）即整批 400 并完整回滚。
  - 自测：`selfcheck.py` 第 6 组注入 `X-Fault-After-Writes=1`，断言故障后订单仍为 `CREATED` 且无任何分录。
- **已知工程边界与局限（诚实披露加分）**：
  1. 跨币种订单的**税基是在折算成结算币种后计算的**（先折算再计税）；严格的属地税务应"按原始币种计税再折算"，当前实现属于工程简化，已在 `pricing.build_split` 的换算段注明。
  2. 部分退款的**佣金回冲采用比例估算**（佣金 × 累计退款比例），超额累进跨档时的精确回冲由月度阶梯清算（`periods/settle-brackets`）与年度返点重算最终校正，属于"在线近似 + 期末精算"的两段式。
  3. `as_of` 余额视图需要重放账本，随账本规模线性增长；未做时点快照物化。
  4. 银行回单"自动凑单"采用确定性深度优先子集和搜索，**候选提现单超过 20 笔时会被截断**，极端场景需人工介入。
  5. 牌价只维护单向配对；未配置反向牌价时以倒数兜底，且反向查找不叠加点差（点差按配置方向生效）。
  6. 审计快照（`audit/snapshot`）为全量导出，未做分页与字段裁剪，数据量极大时响应体较大。
  7. 组织树的"生效时间"缺省切面取系统当前时刻，未来生效的节点变更在生效前不可见；这是刻意选择（避免"预约未来变更"污染当期视图）。

---

## 4. 五条可核验的核心实现声明（必核项）

> 以下 5 条均为**源码中真实落地**的机制，并给出可复现的自测验证方式（三个自测脚本均在沙盒内，可直接 `python selfcheck*.py` 复跑）。

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **全科目五方守恒 + 多次部分退款累计轧差归零**：每笔结算/退款分录满足"商家+平台+代理+骑手+税款 = 顾客现金变动"；多次部分退款用订单级累计状态（`refund_states`）重算**累计**回冲，本次分录 = 新累计 − 旧累计；累计退满 100% 时强制令各方累计回冲精确等于原始分录，剩余净额严格归零（无 ±0.01 死账） | `pricing.py: build_split()`（守恒反解与尾差并回商家）、`pricing.py: compute_goods()`（逐行净额+税额闭合）、`refunds.py: apply_refund()` / `_state_values()` / `_save_state()`（累计回冲与归零）、`ledger.py: Entry` + `write_entry()`（分录唯一事实来源） | `selfcheck.py` 组 2/3（契约 #08/#09 示例逐笔核对 + 取消责任矩阵 8 种组合逐项断言守恒）、组 9（账户余额与组织账本合计对账）；`selfcheck_r2.py` 组 R2-4（多次部分退款后五方剩余净额逐项断言为 `0.00`） |
| C2 | **三轮在线 SQLite 非破坏性表结构迁移与老单兼容**：建表一律 `CREATE TABLE IF NOT EXISTS`，既有表只走 `PRAGMA table_info` 探测后的 `ALTER TABLE ADD COLUMN`；第 1 轮老订单缺新快照列时，退款/争议/清算通过 `settlement_facts()` 从总账分录与订单行反推结算事实，仍可对老订单发起部分退款与月度重算 | `schema.py: migrate()` / `ensure_columns()` / `EXTRA_COLUMNS`（增量列声明）、`refunds.py: settlement_facts()`（老单反推）、`orders.py: _coupon_state()`（老订单券格式兼容） | `selfcheck_r2.py` 组 R2-8：主动 `DROP` 第 2 轮新增表并 `ALTER TABLE DROP COLUMN` 删除新增列模拟"第 1 轮老库"，重启服务后断言老订单/老账本条数不变、新表新列幂等重建 |
| C3 | **活动预算池并发防超支 + 提现防超扣 + 穿仓欠款自动冲抵**：活动预算"校验 + 扣减"与提现"余额校验 + 冻结"都在 `BEGIN IMMEDIATE` 单事务内完成（写写互斥），预算永不扣穿、可用余额永不为负；释放新结算款时优先自动冲抵欠款，`debt/clawback` 可提前结转已满担保期资金强制追偿 | `campaigns.py: consume_coupons()`（预算校验与扣减同事务）、`withdrawals.py: request_withdrawal()`（欠款/超额双拦截 + `pending_withdrawal` 冻结）、`ledger.py: apply_signed_delta(offset_debt=True)`（释放自动冲抵）、`ledger.py: release_settlements()`（含欠款冲抵）、`charges.py: clawback()`（主动追偿） | `selfcheck_r2.py` 组 R2-1（预算耗尽拒单 409 且预算不被扣穿）、组 R2-6（扣穿产生欠款、可用余额归零、追偿返回 `recovered_amount/remaining_debt`）；`selfcheck_r3.py` 组 R3-2/R3-3（8 路并发提现最多 2 笔成功且余额不为负） |
| C4 | **超额累进阶梯回补 + 双模式门店过户 + 关账期间自动寻址路由**：阶梯按累计 GMV 逐段计费；月度清算按最终有效净成交额重算并生成幂等 `ADJUSTMENT`（三方差额和为 0）；门店过户按 `CLEAN_CUTOFF` / `ASSUME_LIABILITIES` 裁定历史在途担保款与责任归属；已关账期间严禁再插分录，迟到事件自动顺延到第一个未关账月 | `pricing.py: progressive_commission()`、`brackets.py: settle_brackets()`、`transfers.py: credited_parties()` / `year_attribution_merchant()`、`orgs.py: store_chain()`（过户后组织树切换）、`periods.py: resolve_period()` / `close_period()`（关账校验 + 顺延路由）、`ledger.py: write_entry()`（落账前统一走期间路由） | `selfcheck.py` 组 8（超额累进精确值断言：平台佣金 1970.09 = 10000×18% + 1214.95×14%）、`selfcheck_r2.py` 组 R2-7（阶梯清算三方差额和为 0 + 幂等）、`selfcheck_r3.py` 组 R3-4（双模式过户归属）、组 R3-5（关账后迟到退款自动顺延至未关账期间）、组 R3-6（返点重算自动路由到未关账期间且幂等） |
| C5 | **多阶段乱序事件暂存汇合 + 故障注入完整回滚 + 银行回单乱序补偿**：完单/取消/退款先于建单到达时进入 `staged_events` 暂存池（返回 202），建单到达后自动汇合结算、退款自动回冲；银行水单先于提现到达时暂存 `UNMATCHED`，提现到达后自动配平核销；写链路命名故障点触发后整笔业务（订单状态 + 分录 + 资金池）一并回滚 | `orders.py: _stage_event()` / `create_order()` 汇合段 / `_drain_staged_refunds()`、`withdrawals.py: _auto_match_pending_statements()` / `_find_subset()`、`db.py: check_stage_fault()` + `DatabaseManager.transaction()`（异常整体 ROLLBACK） | `selfcheck.py` 组 4（完单先到返回 202、建单后汇合、重复完单不二次分录）、组 6（`X-Fault-After-Writes=1` 后订单仍为 CREATED 且无分录）；`selfcheck_r2.py` 组 R2-4（乱序退款暂存后完单自动回冲，`refund_count=1`）；`selfcheck_r3.py` 组 R3-2（水单先到暂存 UNMATCHED，提现到达后自动核销为 MATCHED；`atomic=true` 非法明细整批回滚） |
