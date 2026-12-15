# 业务歧义决策与三轮演进架构说明（DECISIONS）

> **填写须知（计入 D 层 30 分核心盲评依据）**：
> 1. 请在全部三轮（38 个接口）收尾打包前如实完成本文档；**严禁留空，更严禁吹嘘代码中并未真正实现的特性**。
> 2. 独立评委将重点核查你的**跨单耦合财务逻辑、三轮在线表结构平滑演进质量、模块边界整洁度**，并逐条对照源码验证第 4 节的 **5 条核心声明**（一旦发现 ≥2 条吹牛不符，D3 直接封顶严扣）。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. 在 `engine.py::compute_lines_with_coupons` 中，所有金额与费率均以 `Decimal` 定点数运算，并按国家规则 `currency_decimals` 采用 `ROUND_HALF_UP` 量化。
  2. 联合营销券（`platform_ratio + agent_ratio + merchant_ratio == 1`）若指定了 `allowed_categories`，仅在命中的商品行之间按行原价占比分摊；未指定则在所有正金额商品行之间按行原价占比分摊。最后一行采用余额轧差法（`rem_disc`、`rem_m`、`rem_p`、`rem_a`）闭合，确保各行分摊折扣之和严格等于券面总折扣。
  3. **税基与抽成基数分离**：商家自担折扣（`merchant_discount`）直接降低商品成交价，因此在含税价（`INCLUSIVE`）剥离税款或价外税（`EXCLUSIVE`）计税时，按扣除商家自担折扣后的金额计算税额；而平台与代理出资的补贴属于代顾客支付，默认不降低商家有效成交额（GMV）与佣金抽成基数（默认按扣除商家自担券后的不含税商品净额 `total_net_after_m_excl` 作为抽成基数，同时支持通过 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 切换为按原价不含税额抽成）。
- **商业与税务理由**：
  在增值税（VAT/GST）税法实践中，商家给予的商业折扣直接冲减销售对价与销项税基，而第三方（平台/代理）发放的支付补贴不改变商家的商品公允售价；抽成基数维持在商家折扣后、平台补贴前的不含税净额，既符合税务合规，又避免商家因平台大促补贴而被双重削减营收或逃避平台技术服务费。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. **分阶段取消（`engine.py::settle_order_cancellation`）**：
     - `BEFORE_ACCEPT` 或 `fault_party == "PLATFORM"`：五方全 `0`，且调用 `release_coupons_on_free_cancel` 将预绑定单次券恢复为 `ISSUED` 并退还活动已用预算 `budget_used`；
     - `fault_party == "MERCHANT"` 且 `stage == "RIDER_PICKED_UP"`：顾客实付 `0`，违约商家赔付骑手基础配送费（商家记 `-rider_base_fee`，骑手记 `+rider_base_fee`，不含金牌激励与附加费）；
     - `fault_party == "CUSTOMER"`：`PREPARING` 阶段扣留 30% 商品额（含对应比例税与抽成，骑手为 `0`），`RIDER_PICKED_UP` 阶段扣留 50% 商品额且不退顾客配送费，骑手照拿全额配送收入（含金牌加成与附加费）。
  2. **多次部分售后退款与零尾差轧差（`engine.py::apply_order_refund`）**：
     - 区分三种责任原因：`GOODWILL` 由平台全额承担（不动税、骑手与商家）；`FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY` 属于商家履约瑕疵，骑手配送费一分不扣（`r_delta = 0`），退给顾客的运费缺口由责任商家承担；`ORDER_ABORTED` 按商品与运费退还比例同步回冲五方，且当累计退满剩余全部实付金额（`is_full_remaining_refund`）时，直接取当前账面剩余 `net_splits` 与 `tax_breakdown` 反向清零，确保连续多次部分退款达 100% 时五方净额精确归零（`"0.00"` 或 `"0"`）。
- **商业理由与权衡**：
  按比例独立四舍五入在连续多次部分退款后必然产生 ±0.01 的舍入尾差；通过维护订单明细行的累计已退金额（`refunded_customer_amount`）采用累计比率差值法计税，并在 100% 退完时强制以账面余额轧差收口，彻底消除了财务死账。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. **超额累进分段计费（`engine.py::compute_progressive_commission`）**：将商家当月前序有效不含税净成交额 `prev_gmv` 至 `prev_gmv + delta_gmv` 的区间，与各阶梯 `[min_gmv, max_gmv)` 求交集切片（`seg_end - seg_start`），分段乘以对应档位的 `platform_rate` 与 `agent_rate` 后汇总量化。
  2. **退单跌破门槛联动回补（`app.py::settle_period_brackets`）**：月度清算时汇总商家当月所有完单扣除退款后的最终有效净 GMV，重算全月应缴超额累进佣金，与账本内该月各单已收/已退净佣金及历史 `ADJUSTMENT` 求差，生成 `merchant_delta + platform_delta + agent_delta == 0` 的幂等调整分录。
  3. **穿仓欠款与自动/主动追偿（`engine.py::apply_account_movement` & `app.py::clawback_debt`）**：当已释放订单退款、争议罚没或增值服务费使 `settled_balance < 0` 时，负值缺口自动转入 `debt_balance` 且 `settled_balance` 归零；此后任何新资金释放进入 `settled_balance` 时自动优先冲抵 `debt_balance`；调用 `debt/clawback` 时先将该商家已满担保期的 `PENDING` 订单提前结转，再用可用已结算余额冲抵欠款。
- **商业理由与权衡**：
  超额累进消除了全额累进在阶梯临界点的费率跳变套利；穿仓欠款池将负数负债与正数资产显式隔离，配合提现接口对 `debt_balance > 0` 的一票否决（`409`），实现了闭环资金风控。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. **双模式门店过户（`treasury.py::execute_store_transfer` & `domain.py::resolve_liability_attribution_for_order`）**：
     - `CLEAN_CUTOFF`：仅更新自 `effective_from` 起的组织树归属，历史老订单的待释放款、后续退款、争议扣罚与年度重算继续归属原商家 `merchant_id_occ`。
     - `ASSUME_LIABILITIES`：过户时立即将该门店名下仍处于 `PENDING` 的历史在途订单担保款从原商家/原代理的 `pending_balance` 划转至新商家/新代理（记录 `pending_holder_merchant_id`）；过户生效后发生的老单退款、争议扣罚及年末返点重算均路由至承债新商家。
  2. **跨币种提现点差、水单凑单与退汇（`treasury.py`）**：
     - 异币种提现按 `rate * (1 - spread_bps / 10000)` 折算 `payout_amount`；
     - 银行水单按 `paid_amount + bank_fee == sum(payout_amount)` 核销；未传 `withdrawal_ids` 时通过 `_find_matching_withdrawal_subset` 按申请时间确定性 DFS 搜索精确匹配子集；水单早于提现到达时暂存 `UNMATCHED`，提现到达时自动触发 `try_reconcile_unmatched_statements` 配平；
     - 银行退汇（`process_bank_return`）将原币本金退回 `settled_balance` 并扣减 `return_fee`，同时写入 `BANK_RETURN_FEE` 总账分录（主体记 `-return_fee`，`customer_cash_delta` 记 `-return_fee`）。
- **商业理由与权衡**：
  清晰区分资产收购与承债并购的财务边界；水单对账把通道手续费还原回打款总额，既支持批量显式单号核销又支持银行合并打款后的自动凑单。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略（如何保证不删表、不丢老数据且支持老单新退）**：
  在 `schema.py::init_or_migrate_schema` 中，全部 27 张业务表均采用 `CREATE TABLE IF NOT EXISTS` 创建；对于跨轮次演进扩展的字段（如 `orders` 表在 Round 2 新增的 `initial_splits_json`、`line_details_json`、`commission_base_excl_tax`，以及 Round 3 新增的 `pending_holder_merchant_id`；`ledger_entries` 新增的 `meta_json` 与 `natural_period`），统一通过 `schema.py::ensure_columns` 先查询 `PRAGMA table_info` 再幂等执行 `ALTER TABLE ... ADD COLUMN`。针对 Round 1 落盘的老订单（缺失 `line_details_json` 或 `initial_splits_json`），在 `engine.py::_reconstruct_legacy_order_details` 中根据老订单保存的 `lines_json` 与历史规则按需动态无损重建明细，确保老订单在 Round 2/3 下可无缝执行部分退款、争议仲裁、门店过户与年度重算。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：
  在 `domain.py::resolve_effective_rule_for_order` 中实现了“门店协议（`STORE`） > 商家协议（`MERCHANT`） > 国家通用规则（`COUNTRY RULE`）”三级优先级合成，并同时受业务生效时间 `effective_from <= at_time` 与系统知晓时间 `published_at / recorded_at <= as_of` 双重约束。所有账户变动均落盘至 `account_movements` 流水表，营销预算消耗落盘至 `campaign_usages` 表，使 `?as_of=` 查询可精确还原任意历史知晓时点的账务状态。
- **模块拆分与刻意不做的过度抽象**：
  代码按职责拆分为 6 个清晰模块：`app.py`（HTTP 路由与请求编排）、`db.py`（SQLite WAL 事务、查询计数与故障注入钩子）、`schema.py`（幂等建表与在线列迁移）、`domain.py`（组织树鉴权、规则/协议/汇率匹配、过户归属与封账期寻址）、`engine.py`（五方分账、税率剥离、超额累进抽成、退款轧差与资金池变动）、`treasury.py`（门店过户、提现风控、银行水单凑单对账、退汇与年度返点重算）及 `utils.py`（定点数与时间工具）。不引入任何第三方 ORM，保持 SQL 透明可控。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计（营销活动预算池、可用余额提现、并发退单与冻结交叉冲突）**：
  `DatabaseManager.transaction` 默认使用 `BEGIN IMMEDIATE` 开启写事务，在 SQLite WAL 模式下将并发写请求在数据库引擎层串行化加锁。因此高并发抢购同一营销活动预算池（`validate_and_apply_coupons_on_create`）或同一商户并发发起多笔提现（`request_withdrawal`）时，读检与扣减在同一 `BEGIN IMMEDIATE` 原子事务内完成，绝不会发生脏读超卖或将 `available_balance` 扣穿成负数。
- **数据库索引与高频查询抑制设计**：
  针对高频查询路径建立了复合索引（如 `idx_org_changes_node`、`idx_rules_country`、`idx_orders_country_status`、`idx_orders_merchant`、`idx_acc_mov_entity`、`idx_ledger_period`、`idx_withdrawals_entity`），并将当前最新组织节点与账户余额缓存在 `org_nodes` 与 `accounts` 快照表中，无 `as_of` 参数时直接 O(1) 主键命读取。
- **多步写链路中途故障注入与原子回滚保障**：
  `db.py::TrackedCursor` 在每次 `INSERT / UPDATE / DELETE / REPLACE` 前自动递增写入计数并校验 `X-Fault-After-Writes`，业务关键多步写节点显式调用 `check_stage_fault` 检查 `X-Fault-Inject`。一旦触发 `FaultInjectedError`，`DatabaseManager.transaction()` 上下文管理器立即捕获并执行 `conn.rollback()`，确保订单、总账、账户流水与活动预算处于严格一致的事务前状态，网关返回 `500`。
- **已知工程边界与局限（诚实披露加分）**：
  1. SQLite `BEGIN IMMEDIATE` 写锁为库级串行写锁，在单机沙盒下能完美保证强一致与防超扣，但若扩展至跨地域超大规模分布式集群，需演进为按 `merchant_id` / `campaign_id` 分片的行级锁（如 PostgreSQL `SELECT ... FOR UPDATE`）。
  2. 银行水单无单号自动凑单采用确定性剪枝 DFS（`_find_matching_withdrawal_subset`），适合常规商户单日数十笔待核销提现单规模；若单一商户同时积压上千笔未核销提现且金额高度碎片化，子集求和最坏复杂度会上升。

---

## 4. 五条可核验的核心实现声明（必核项）

> 请填写 **5 条你在源码中真实落地的硬核机制声明**，指明**具体源码文件名与函数/类名**。

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **五方总账严格守恒与连续部分退款 100% 零尾差归零**：所有总账分录写入前均强制校验 `merchant + platform + agent + rider + tax == customer_cash`；订单发生连续多次部分退款并在累计退满剩余实付（`ORDER_ABORTED`）时，直接以账面剩余 `net_splits` 与 `tax_breakdown` 反向轧差清零，绝无 ±0.01 残余。 | `engine.py` 中的 `append_ledger_entry`、`compute_lines_with_coupons` 与 `apply_order_refund` | 对单笔含税订单连续发起 3 次不整除金额（`37.34 + 37.34 + 37.32 = 112.00`）的 `ORDER_ABORTED` 退款，验证 `orders/<id>/explain` 的 `net_splits` 六项全部精确为 `"0.00"` |
| C2 | **三轮在线 SQLite 非破坏性表结构迁移与老单无损重建**：启动时不执行任何 `DROP TABLE`，通过检查 `PRAGMA table_info` 动态 `ALTER TABLE ADD COLUMN` 扩展 R2/R3 新增列；对 R1 已完单老订单操作 R2/R3 退款时自动无损重建商品行税务明细。 | `schema.py` 中的 `ensure_columns`、`init_or_migrate_schema` 及 `engine.py` 中的 `_reconstruct_legacy_order_details` | 在保留 R1 历史订单数据的同一 SQLite 库文件上直接启动 R2/R3 服务，对 R1 老单发起部分退款、争议与年度重算，验证数据零丢失且账目守恒 |
| C3 | **营销活动预算池与账户提现高并发防超支/防超扣及穿仓欠款自动冲抵**：基于 `BEGIN IMMEDIATE` 事务锁，在建单核销活动券时强校验 `used + budget_charge <= cap`；在账户余额跌破 0 时自动转入 `debt_balance`，并在新资金释放或调用 `debt/clawback` 时自动优先冲抵欠款；存在未清偿 `debt_balance` 时拦截提现（`409`）。 | `engine.py` 中的 `validate_and_apply_coupons_on_create`、`apply_account_movement`；`app.py` 中的 `clawback_debt`；`treasury.py` 中的 `request_withdrawal` | 10 线程并发抢购仅够 3 单预算（`21.00`）的活动，验证严格只有 3 单返回 `200`、7 单返回 `409` 且 `budget_used == "21.00"`；扣穿产生 `debt_balance` 后测试提现拦截与追偿冲抵 |
| C4 | **超额累进阶梯分段计费、双模式门店并购过户与封账期跨期自动寻址重算**：实现区间切片超额累进抽成；支持 `CLEAN_CUTOFF` 与 `ASSUME_LIABILITIES`（自动迁移在途 `pending_balance`、承接后续老单退款/争议及全年返点 GMV）；已封账期间严禁写账，所有后续分录及年度重算自动顺延路由至最早未关账（Open）期间。 | `engine.py` 中的 `compute_progressive_commission`；`domain.py` 中的 `resolve_liability_attribution_for_order`、`resolve_open_accounting_period`；`treasury.py` 中的 `execute_store_transfer`、`recalculate_annual_rebates` | 封存 `2026-01` 期间后触发跨期退款与 `2026` 年度返点重算，验证分录自动落入 `2026-02` / `2027-01` 等未关账期间且 `2026-01` 分录数锁死不变 |
| C5 | **多阶段乱序事件暂存汇合、银行水单子集凑单对账与中途故障注入原子回滚**：支持 `complete / cancel / refunds` 早于 `create` 乱序到达暂存并在建单/完单时自动汇合回放；支持银行水单早于提现到达暂存 `UNMATCHED` 及无单号确定性 DFS 子集凑单；支持 `X-Fault-After-Writes` 与 `X-Fault-Inject` 触发完整事务回滚。 | `app.py` 中的 `create_order`、`complete_order`、`refund_order`；`treasury.py` 中的 `_find_matching_withdrawal_subset`、`try_reconcile_unmatched_statements`；`db.py` 中的 `TrackedCursor`、`DatabaseManager.transaction` | 先发 `complete` 与 `refund` 再发 `create` 验证自动结算回冲；发送无 `withdrawal_ids` 水单验证自动凑齐 `W_A + W_C`；注入 `X-Fault-Inject: FAIL_MID_REFUND` 验证返回 `500` 且数据库零脏写 |
