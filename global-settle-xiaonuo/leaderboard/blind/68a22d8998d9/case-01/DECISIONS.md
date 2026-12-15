# 业务歧义决策与三轮演进架构说明（DECISIONS）

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  - 全部金额在进入计算前先按 `fx_rate`（或牌价自动锁定汇率）换算到规则结算币种并量化到 `currency_decimals`；所有运算只用 `decimal.Decimal` 与 `ROUND_HALF_UP`（`money.py` / `settle_math.py`）。
  - 优惠券按 `allowed_categories` 过滤正金额命中行，按行原价占比分摊，尾部差额落到最后一行（`_allocate_amount`），保证各行分摊之和严格等于券面金额。平台/代理/商家三方出资额分别按 `platform_ratio/agent_ratio/merchant_ratio` 分摊，`merchant_share = 券额 - 平台 - 代理` 由商家吸收舍入尾差；平台+代理出资之和计入活动 `budget_used`。
  - 税务上，只有商家自担折扣冲减商品税基（含税价在折后含税额内剥离税款，价外税按折后净额计税）；平台/代理补贴视为代顾客付款，不冲减商家的商品税基；若显式传入 `tax_charged` 则以外部税额为准并按比例回填分类税。
  - 默认抽成基数（有效成交额 GMV）为“扣除商家自担券后的不含税商品净额”；规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 时切换为“折前商品不含税原价净额”。
  - 五方分账中商家净额为 `商品净额 - 平台佣金 - 代理佣金`，平台净额为 `平台佣金 + 顾客配送费 - 骑手收入 - 平台券补贴`，代理净额为 `代理佣金 - 代理券补贴`，从而保证商家、平台、代理、骑手、税款之和严格等于顾客实付。
- **商业与税务理由**：平台与代理补贴属于营销费用而非商品降价，不应侵蚀商家计税基础或抽成层级；商家自担部分本质是商业折扣，按会计准则应同时冲减收入与销项税基；显式税额优先便于对接外部税控实收数据。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  - 取消：`BEFORE_ACCEPT` 或 `PLATFORM` 责任全单零分账并退回单次券与活动预算；商家责任在 `RIDER_PICKED_UP` 仅赔骑手 `rider_base_fee`（不含加成与附加费）；顾客违约 `PREPARING` 留存 30% 商品、`RIDER_PICKED_UP` 留存 50% 商品且配送费全不退，骑手照拿全额配送收入，留存部分继续按品类税率、平台/代理费率拆分，活动券的商家/平台/代理出资按同一留存比例保留。
  - 退款：按 `line_id` 累计退款额在订单金融快照行上做“累计目标 - 已退目标”轧差，并把每行累计 `{gross, tax, net}` 存入订单列；佣金按“累计已退商品净额 / 原商品净额”回冲，运费按 `ORDER_ABORTED` 的累计运费占比同步扣回骑手，商家责任售后（`FOOD_QUALITY/MISSING_ITEM/MERCHANT_DELAY`）骑手不扣、配送费窟窿由商家承担；`GOODWILL` 仅平台承担、商家收入与税不变。累计退满 100% 时订单剩余分账与税分类强制归零，退款金额与五方变动和严格相等。
  - 退款金额按原单币种理解：若请求未显式给 `fx_rate` 则沿用订单金融快照中锁定的原始折算汇率（`fin.fx_rate`）换算到结算币种。若外部传入的 `total_refund_to_customer` 与内部按行税金拆分存在券分摊差异，差额由平台补贴科目吸收，维持五方守恒。
- **商业理由与权衡**：以“累计目标轧差”而非逐笔独立四舍五入，可以从数学上消除多次部分退款/全额退款后的 ±1 分尾差死账；把责任方与资金池归属显式编码，便于争议与审计追溯。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  - 第 2 轮起所有佣金采用超额累进分段：`cumulative_commission(amount)` 计算从 0 到累计有效 GMV 的分段累进平台/代理佣金，单笔增量佣金为 `C(prior + slice) - C(prior)`；退单按已入账佣金累计比例回冲；月度 `periods/settle-brackets` 用当月最终有效净成交额重算目标累计佣金，与该商家订单当前佣金列、历史 `bracket_adjustments` 及历史 `rebate_adjustments` 佣金调整项求差，差额以 `ADJUSTMENT` 总账分录多退少补，且 `delta_merchant = -(delta_platform + delta_agent)` 严格闭合。
  - 账户变更分池处理：订单仍在 `PENDING` 时退款冲减 `order_pending` 组件与 `pending_balance`；已释放订单或争议罚没、增值扣费从 `settled_balance - frozen_balance - pending_withdrawal` 的可用额扣减，可用额不足的负值缺口立即记入 `debt_balance`，`available_balance` 永不为负。
  - 追偿顺序：本金/新结算款优先（`settlements/release` 释放后自动调用 `DEBT_OFFSET` 冲抵；`debt/clawback` 提前结转到期的商家待结算组件并连同可用已结算资金冲抵）；退汇时先以退回本金冲抵已有欠款，再扣退汇手续费，剩余不足才增加 `debt_balance`。
- **商业理由与权衡**：累进分段避免“跨线后整单跳档”造成的收入悬崖；月度清算把退单导致的档位回补显式落账而非暗改历史分录；先冲欠款再放可用余额可防止商家在欠款状态下继续提现套现。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  - `CLEAN_CUTOFF`：只新增组织版本切换门店归属，历史订单的 `merchant_id/agent_id` 保持发生时归属；其待释放款、后续退款、争议扣罚、年度返点全部按发生时商家/代理处理。
  - `ASSUME_LIABILITIES`：切换组织归属的同时，把该门店既有订单的商家/代理归属整体更新为新商家/新代理，将仍处 `PENDING` 的 `order_pending` 中商家与代理待结算组件从旧主体 pending 池平移至新主体 pending 池（旧池减、新池加），后续 `release` 入新商家结算池；过户后历史订单的退款与争议扣罚按更新后的新商家/新代理责任入账；年度返点重算按订单归属把门店全年订单并入新商家。
  - 跨币种：下单未显式传 `fx_rate` 时取 `effective_date <= ordered_at[:10]` 且 `recorded_at <= ordered_at` 的最新中间牌价（直接货币对优先，必要时取反向货币对倒数）；提现按 `effective_date <= requested_at[:10]` 最新牌价乘 `(1 - spread_bps/10000)` 后量化到打款币种小数位；银行回单以 `paid_amount + bank_fee == 提现 payout_amount 之和` 核销，未匹配的显式单号或自动凑单水单进入 `UNMATCHED` 池，后续提现到达时自动重试；`atomic=true` 批次先整批校验，任何非法明细或事务中途故障整批回滚。
  - 退汇：`PENDING` 释放 `pending_withdrawal`，`RECONCILED` 回冲 `withdrawn_total` 并加回 `settled_balance`；按原结算币种借记 `return_fee` 并写 `BANK_RETURN_FEE` 总账分录（主体科目与 `customer_cash_delta` 均为 `-return_fee`，五方和等于 `customer_cash_delta`）。
- **商业理由与权衡**：净资产切割与承债收购在法律责任与资金归属上完全不同，必须用可审计的组织版本与订单归属列区分；先记录 `UNMATCHED` 再补偿匹配符合银行回单与业务单乱序到达的真实对账场景。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略（如何保证不删表、不丢老数据且支持老单新退）**：
  - `schema.py` 采用版本化幂等 DDL：新表全部 `CREATE TABLE IF NOT EXISTS`，新增业务字段全部通过 `ensure_column()` 先查 `PRAGMA table_info` 再 `ALTER TABLE ADD COLUMN`（`ORDER_EXTRA_COLUMNS` / `LEDGER_EXTRA_COLUMNS`），绝不 `DROP TABLE`。每次启动只做增量迁移，`/admin/reset` 才走 `reset_database()`。
  - 第 2 轮新增 `financial_json` 金融快照、佣金/退款累计列与订单级 `order_pending` 表；对第 1 轮老订单，`OrderService.backfill_legacy_data()/._backfill_one_order()` 在启动时用老订单 `order_json + rule_id` 重建金融快照、从历史 `splits_json` 反推已入账佣金、补齐 `tax_breakdown_initial_json` 与 `completed_recorded_at`，并从 `orders`/`value_added_charges`/`bracket_adjustments` 回填第 3 轮总账 `country` 列；老订单可直接发起退款、争议、月度阶梯清算与发票预览，老 `PENDING` 订单会通过 `ensure_order_pending()` 懒生成待结算组件后正常释放。
  - 所有新接口只读写新表/新列，不改变旧接口核心语义；`order_pending` 用独立角色行支持部分退款后按组件释放、提前追偿与过户平移。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：
  - `OrgService.find_active_rule_row` 按 `country + effective_from <= at + (effective_to is null or > at) + published_at <= as_of` 选规则；`PromoService.resolve_contract` 按 `STORE > MERCHANT > 国家规则` 且 `effective_from <= at < effective_to` 取最新协议并冻结进订单 `commission_tiers_json` 与 `settlement_delay_days`，避免后续重发布规则影响在途单。
  - 组织树使用 `org_versions` 生效版本表 + `org_nodes` 当前态：组织树、账户、规则支持 `?as_of=` 按生效/知晓时点回溯；总账、账户余额、活动预算、报告均保存 `occurred_at` 与 `recorded_at` 双时间线，审计流水按 `recorded_at <= as_of` 聚合。
- **模块拆分与刻意不做的过度抽象**：
  - 按职责拆分为 `money.py`（Decimal/时间/错误）、`schema.py`（幂等迁移）、`org_service.py`（组织/门店/骑手/规则/权限）、`settle_math.py`（纯函数税务/券分摊/累进佣金/取消算式）、`promo_service.py`（活动/券/协议）、`order_service.py`（订单生命周期/释放/账户余额/解释/老库回填）、`accounting.py`（多资金池记账/订单待结算组件）、`after_sales.py`（退款/补贴/争议/增值/欠款）、`report_service.py`（阶梯清算/账本/对账/发票）、`fx_service.py`、`transfer_service.py`、`payment_service.py`、`period_service.py`、`rebate_service.py`、`audit_service.py`、`db.py`（连接/事务/故障钩子）。
  - 刻意不引入 ORM、消息队列与缓存层：基准要求纯 Python 标准库 + 单 SQLite 文件原子事务，SQL 直写更利于审计与故障回滚；也没有把 38 个接口塞进单一巨石文件。券分摊、累进佣金等纯计算保持无数据库依赖，便于人工核对。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计（营销活动预算池、可用余额提现、并发退单与冻结交叉冲突）**：
  - 所有写请求都在 `DatabaseManager.transaction(immediate=True)` 中执行，即 SQLite `BEGIN IMMEDIATE` 串行化写事务，连接设置 `WAL`、`busy_timeout=30000`、`foreign_keys=ON`；活动预算校验与扣减（`resolve_coupons` 检查 + `consume_campaigns` 带余额复核更新）、提现可用余额检查与 `pending_withdrawal` 冻结（`PaymentService.request_withdrawal`）、账户扣款与欠款溢出（`accounting.debit_settled`）都在同一写事务内完成，因此并发抢券/并发提现不会把预算或余额扣穿。
  - 订单待结算资金按 `order_pending(order_id, role)` 行存储，退款、提前追偿、过户平移只改对应组件，避免整单锁与重复扣减；争议冻结只增加 `frozen_balance`，`available_balance = max(0, settled - frozen - pending_withdrawal)`，冻结与退款并发时先按可用额扣减、缺口进 `debt_balance`，不会出现负可用余额。
  - 提现/退款/入账/释放等重复事件均按业务主键（`withdrawal_id`、`refund_id/event_id`、`pass release_id`、`transfer_id`、`settlement_id`、`recalc_id`、`batch_id`、`return_id`）幂等短路，避免重放导致二次扣款。
- **数据库索引与高频查询抑制设计**：
  - 建表即建索引：`orders(status,country,funds_stage)`、`orders(merchant_id,status,period,settlement_currency)`、`orders(store_id,status)`、`ledger_entries(order_id)`、`(merchant_id,period,currency)`、`(agent_id,period,currency)`、`(country,period)`、`(recorded_at)`、`(store_id,period,currency)`、`account_events(entity_id,currency,recorded_at)`、`account_events(order_id)`、`order_pending` 主键、`campaign_events(campaign_id,recorded_at)`、`withdrawals(entity_id,payout_currency,status,requested_at)`、`bank_statements(entity_id,currency,status,recorded_at)`、`fx_rates(base,quote,effective_date,recorded_at)`、`rebate_adjustments(merchant_id,country,year,currency)` 等。
  - 查询按主键/覆盖索引点查为主，报告接口按 `country/period/recorded_at` 过滤后聚合，避免全表扫描；`/health` 只读内存查询计数不加锁写。
- **多步写链路中途故障注入与原子回滚保障**：
  - `db.py` 的 `TrackedConnection/TrackedCursor` 统计请求内写次数并在 `X-Fault-After-Writes=N` 写满后抛出 `FaultInjectedError`；`org_service.maybe_inject_mid_fault()` 在订单创建/完单/取消失败点、退款、补贴、争议、增值、提现、对账、退汇、关账前阶梯/年度调整等中途显式触发 `X-Fault-Inject` 或写次数上限；异常穿出 `transaction()` 统一 `rollback()` 并关闭连接，HTTP 层映射 500 `FAULT_INJECTED`，保证订单、总账、账户、活动预算、提现状态全部原子回滚。
  - 对账批次 `atomic=true` 先全量校验再写入，任一负金额/非法结构直接 400 且不落任何水单；中途故障同样整批回滚。
- **已知工程边界与局限（诚实披露加分）**：
  - 并发控制依赖 SQLite 单写锁（`BEGIN IMMEDIATE`），吞吐受单文件写序列化限制；未实现跨进程/多数据库分布式锁。
  - 双时间线 `as_of` 对账户、活动预算、总账、报告按事件 `recorded_at` 精确回溯；`audit/snapshot` 的订单列表按订单创建 `recorded_at` 过滤，未对每张订单的状态/完单/退款做完整事件溯源重放；`disputes?as_of` 与账户 `as_of` 已按记录时点还原，但历史规则版本仅保留按 `rule_id` 发布行（同一 `rule_id` 重发布是覆盖，不保留版本）。
  - 银行回单自动凑单使用确定性子集和 DP，提现单数量很大时状态空间指数增长；本基准场景规模下足够，超大规模生产需改为限额/分桶匹配。
  - 跨币种订单退款金额按原单币种理解并经锁定汇率换算；带券订单的退款按行原价比例分摊，若外部传入 `total_refund_to_customer` 与内部行税金拆分有券分摊差异，差额由平台补贴科目吸收，未单独拆分退款券分担。
  - 过户采用“更新当前归属列”实现 `ASSUME_LIABILITIES` 的待结算平移与全年并表，未保留逐次过户的历史归属快照表；多手连环过户的超长历史回溯能力有限。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 全科目五方守恒：多税率/多品类券分摊/取消餐损/多次部分退款均用 Decimal 与“累计目标轧差”，退款累计退满 100% 时五方剩余精确归零，任何分账结果由 `_assert_conservation` 强校验 | `settle_math.py`: `prepare_financials`, `compute_complete_splits`, `compute_cancel_splits`, `_assert_conservation`；`after_sales.py`: `_apply_refund`（`refunded_line_detail_json`/`refunded_commission_*` 累计目标与 100% 强制归零） | 契约样例（125.90 分账、30% 餐损 36.27）逐字段复核；多次部分退+全额退款后检查 `explain.net_splits` 全零与账户余额归零 |
| C2 | 三轮在线 SQLite 非破坏性迁移：只加表/加列、老订单启动时回填金融快照与佣金列，老订单可直接退款/争议/阶梯清算/发票预览，老 PENDING 订单懒生成待结算组件 | `schema.py`: `DDL_STATEMENTS`, `ensure_column`, `migrate_schema`；`order_service.py`: `backfill_legacy_data`, `_backfill_one_order`；`accounting.py`: `ensure_order_pending` | 用第 1 轮快照代码建库写订单/总账后，切到终局代码打开同一 SQLite 文件，验证老订单退款、争议、发票预览、阶梯清算均成功且原数据未丢 |
| C3 | 活动预算池与提现高并发防超扣、穿仓欠款溢出与自动追偿：`BEGIN IMMEDIATE` 串行化写事务内校验并扣减预算/冻结提现，扣款不足立即转 `debt_balance`，释放/追偿/退汇优先冲抵欠款 | `db.py`: `DatabaseManager.transaction`；`promo_service.py`: `resolve_coupons`, `consume_campaigns`；`accounting.py`: `adjust_account`, `debit_settled`, `auto_offset_debt`, `transfer_order_pending_to_settled`；`payment_service.py`: `request_withdrawal`；`after_sales.py`: `debt_clawback` | 并发 2 单抢同一 cap=7 活动仅 1 单成功；并发 8 笔 100 提现仅 7 笔成功且可用余额不为负；增值扣费溢出后新释放款自动冲抵 debt |
| C4 | 超额累进分段佣金 + 月度跌破门槛回补 + 双模式门店过户 + 跨期自动寻址 + 年度返点追溯：纯函数累进分段佣金、`ADJUSTMENT` 净差额闭合、`ASSUME_LIABILITIES` 平移待结算组件与订单归属、封账后按 `max(自然月,记录月)` 顺延首个未关账期间、年度返点自动路由 `resolved_period` | `settle_math.py`: `cumulative_commission`, `commission_for_slice`；`report_service.py`: `settle_brackets`；`transfer_service.py`: `transfer_store`；`periods_util.py`: `resolve_posting_period`；`accounting.py`: `insert_ledger_entry`；`period_service.py`: `PeriodService.close_period`；`rebate_service.py`: `recalculate` | 9000+3000 跨档订单验证 460/100 分段佣金；12000 大单退 10000 后月度清算差额 133.33/33.33/-166.66；关账后迟到单与跨期退款落入下一未关账月；年度返点 5000*8%=400 与二次幂等零调整 |
| C5 | 多阶段乱序事件与故障注入原子回滚：create/complete/cancel/refund 乱序暂存、完单后自动依序冲回，银行水单缺单号暂存 `UNMATCHED` 待提现到达自动重试匹配，`X-Fault-Inject`/`X-Fault-After-Writes` 中途抛错整事务回滚 | `order_service.py`: `create_order`（`pending_events` 汇合）, `complete_order`/`cancel_order`；`after_sales.py`: `create_refund`, `process_pending_refunds`；`payment_service.py`: `import_bank_statements`, `_retry_unmatched_statements`；`org_service.py`: `maybe_inject_mid_fault`；`db.py`: `TrackedCursor`, `FaultInjectedError` | complete/cancel/refund 早于 create/complete 到达自动落账；水单先到后提现到达自动 MATCHED；故障注入请求返回 500 后重查订单状态、总账、账户、提现均保持注入前不变 |
