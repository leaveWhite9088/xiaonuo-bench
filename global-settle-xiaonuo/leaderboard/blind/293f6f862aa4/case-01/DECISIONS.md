# 业务歧义决策与三轮演进架构说明（DECISIONS）

> 本文档所列全部业务裁量、表结构迁移机制、并发锁策略及第 4 节 5 条核心实现声明，均与当前沙盒源码（`app.py`、`db.py`、`core/*.py` 及 `tests_self_verify.py`）逐行严格对应，全程采用 `decimal.Decimal` 定点数运算，零 `float` 参与金额计算。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. **品类级折扣分摊与最大余数尾差闭合**：当优惠券或活动指定 `allowed_categories` 时，仅在命中品类的正金额商品行之间按各行原价权重切分折扣；未限定品类时在全部正金额商品行之间按原价权重切分。分摊使用最大余数法（`core/utils.py::allocate_proportional`），确保各行分摊折扣之和严格等于券面总折扣、各行商家自担折扣之和严格等于 `discount_amount * merchant_ratio`。
  2. **商家折扣冲减税基，平台/代理补贴视同代付**：商家出资部分（`merchant_ratio`）本质是商业让利（价格折让），直接冲减商品成交对价，在 `INCLUSIVE` 模式下按 `行含税原价 - 行商家自担折扣` 剥离内含税，在 `EXCLUSIVE` 模式下按 `行不含税原价 - 行商家自担折扣` 乘品类税率计税（若外部显式传入非空 `tax_charged` 则优先采信外部实收税额并按税基权重分摊至各品类）；平台与代理出资部分（`platform_ratio + agent_ratio`）属于第三方营销补贴代付，既不冲减商品税基，默认也不降低商家有效成交额（默认以扣除商家自担折扣后的不含税商品净额作为抽成基数与月度/年度有效 GMV，同时支持通过规则 `ext_config.commission_base_mode == "GROSS_EX_TAX"` 切换为折扣前不含税原价抽成）。
  3. **活动预算池口径**：仅将 `platform_disc + agent_disc` 计入营销活动 `budget_used`；若订单在 `BEFORE_ACCEPT` 或因平台/商家全责全额退还顾客取消，系统自动将单次预绑券恢复为 `ISSUED` 并原路退回活动预算与订单计数。
- **商业与税务理由**：符合欧盟 VAT 与亚太消费税/GST 对“卖方商业折扣（Seller Discount）调减应税对价、第三方平台补贴（Third-party Consideration）维持应税对价不变”的税法通行准则；同时防止商家为使用平台大促补贴而被迫对自身让利部分重复缴纳佣金，兼顾税务合规与商户公平性。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. **分阶段取消裁定**：`BEFORE_ACCEPT` 或 `PLATFORM` 责任取消全额退还顾客（五方全 `0`）；`MERCHANT` 责任取消顾客全退，但若已处于 `RIDER_PICKED_UP` 阶段，由商家赔付骑手 `rider_base_fee` 空跑费（不含金牌加成与附加费，商家记 `-rider_base_fee`、骑手记 `+rider_base_fee`，五方和为 `0`）；`CUSTOMER` 违约取消在 `PREPARING` 阶段留存 30% 商品额（运费全退、骑手为 `0`），在 `RIDER_PICKED_UP` 阶段留存 50% 商品额且运费 100% 不退（骑手照拿含附加费与金牌加成的全额配送收入）。
  2. **售后退款三类责任隔离**：
     - `GOODWILL`（平台关怀赔付）：商家货款、代理佣金、骑手收入与税款均保持不变，退款全额由平台承担（`platform_delta = -R, customer_cash_delta = -R`），且不扣减商家的有效 GMV；
     - `FOOD_QUALITY` / `MISSING_ITEM` / `MERCHANT_DELAY`（商家履约瑕疵）：骑手已完成配送履约，骑手配送收入一分不扣（`rider_delta = 0`）；商品款、税款及平台/代理抽成按累计退还比例回冲，若同时退还了顾客部分或全部配送费，该笔无法向骑手追索的运费缺口全部沉降由责任商家承担；
     - `ORDER_ABORTED`（履约中止退单）：商品、税、平台/代理佣金与补贴按剩余未退商品比例轧差，骑手配送收入按剩余未退运费比例（免运费单按剩余商品比例）同步扣回。
  3. **累计余额目标轧差法（Cumulative Target Ratcheting）消除尾差**：在 `core/refunds.py::_execute_single_refund` 中不采用“单次退款额 × 费率”的独立舍入累加，而是记录每单完单初始基线（`initial_settlement_json`）与累计退款进度（`refund_progress_json`），每次退款先按最新累计未退比例计算各方**目标剩余余额**（`quantize_money(init * rem_ratio)`），再减去账面当前留存值得到本次 `delta`；最终通过 `merchant_delta = customer_cash_delta - platform_delta - agent_delta - rider_delta - tax_delta` 锁定单笔五方守恒。当 `ORDER_ABORTED` 经任意笔畸零金额累计退满 100% 时，`rem_ratio == 0`，五方目标剩余值全部精确收敛为 `"0.00"`（或 `"0"`），彻底杜绝 ±1 分钱死账残留。
- **商业理由与权衡**：独立按笔乘率舍入在 3 次以上部分退款后极易因 `ROUND_HALF_UP` 偏向累积产生 1~2 分钱超退或残余；采用“期末目标余额减期初余额”的财务累计轧差法，既保证中间每笔分录五方守恒，又在数学上严格保证 100% 全退时全科目精确归零。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. **超额累进跨档切片**：在 `core/contracts_brackets.py` 中定义精确未舍入累计佣金函数 $F(G) = \sum_k \max(0, \min(G, U_k) - L_k) \cdot r_k$，当单前序已完单净有效基数为 $G_0$、本单基数为 $\Delta G$ 时，本单佣金取 `quantize_money(F(G_0 + ΔG) - F(G_0), decimals)`，同时遵循**门店专属协议 > 商家专属协议 > 国家通用规则**覆盖优先级。
  2. **退单跌破门槛月度回补（`periods/settle-brackets`）**：按时间序重放商家当月全部已完成订单扣减售后退款后的最终净 `comm_base_net`，重算全月应缴累进佣金并与“订单实收净佣金 + 历史已入账阶梯调整额”求差，生成幂等的 `ADJUSTMENT` 分录（`delta_merchant_net = -(delta_platform_net + delta_agent_net)`）。
  3. **五资金池严格守恒与穿仓欠款追偿顺序**：账户体系维持恒等式 `pending_balance + settled_balance + pending_withdrawal + withdrawn_total - debt_balance == 累计净分账收益`，其中 `available_balance = max(0, settled_balance - frozen_balance - debt_balance)`。当在途单发生退款时优先冲减该单 `pending_balance`；当已释放单发生退款、仲裁罚没、增值扣费或退汇手续费时，仅从**可自由支配的已入账余额**（`max(0, settled_balance - frozen_balance)`，绝不侵占已冻结风控款与 `pending_withdrawal` 在途提现本金）中扣减，不足部分自动记入正值 `debt_balance`（`settled_balance` 与 `available_balance` 归零不穿负）。此后每当 `settlements/release` 释放新款、银行退汇退回本金或主动调用 `debt/clawback`（提前结转已满担保期的在途单并归集解冻释放后的自由 `settled_balance`）时，资金均**第一顺位自动冲抵 `debt_balance`**，清偿完毕后的盈余才恢复为正的 `settled_balance` 与 `available_balance`。
- **商业理由与权衡**：严格隔离 `frozen_balance`（争议专款）与 `pending_withdrawal`（银行打款在途本金），防止商家发生其他售后穿仓时把正在走银行清算通道的资金扣乱导致银企对账失衡，同时确保任何存在未清偿 `debt_balance` 的主体在提现入口被 `409` 硬性熔断。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. **双模式门店过户链式追踪（`core/fx_transfer.py`）**：两模式均在 `org_changes` 追加自 `effective_from` 生效的新父节点记录，使交割后新单自动归属 `new_merchant_id`。对交割前已发生的历史订单：
     - `CLEAN_CUTOFF`（净资产切割）：历史在途 `PENDING` 款、交割后新发的售后退款、关联争议罚没与年末返点重算均锁定原发生时商家（`merchant_id_occ`）及原代理；
     - `ASSUME_LIABILITIES`（承债整体收购）：过户瞬间原子迁移该门店所有历史未释放 `PENDING` 订单的商家待结算份额至 `new_merchant_id`；交割生效后（事件发生时间 `>= effective_from`）新发的售后退款与关联争议扣罚通过 `resolve_post_event_liability_owners` 链式解析由受让新商家及新代理承担；年度返点与佣金重算（`rebates/recalculate`）亦将该门店全年有效成交额并入 `new_merchant_id` 合并计档，并按归属基数比例结转原商家名下已做过的月度阶梯回补额以避免重复计费。
  2. **跨币种汇率锁定与换汇点差**：跨币种订单在建单时若未传 `fx_rate`，自动取不晚于 `ordered_at[:10]` 最新牌价中间价 `rate`（不含点差）锁定，后续退款缺省沿用该锁定汇率以消除汇兑错配；跨币种提现按不晚于 `requested_at[:10]` 的牌价扣除 `spread_bps` 计算实付打款额 `payout_amount = round(amount * rate * (1 - spread_bps / 10000))`。
  3. **含费银行水单凑单与退汇冲正**：核销标准统一为 `paid_amount + bank_fee == sum(payout_amount)`；未传 `withdrawal_ids` 时按 `(requested_at_ts ASC, withdrawal_id ASC)` 确定性顺序搜索精确子集凑单核销；提现单未到齐时暂存 `UNMATCHED` 并在后续 `withdrawals/request` 到达时自动触发补偿核销。银行退汇（`PENDING` 或 `RECONCILED` 均可退）将原币本金退回已结算池优先抵债，扣收 `return_fee` 并写入 `BANK_RETURN_FEE` 总账分录（对应主体记 `-return_fee`，外部现金流 `customer_cash_delta` 记 `-return_fee`，保持五方守恒）。
- **商业理由与权衡**：准确还原真实商业并购中“资产收购切老债”与“股权/承债收购包老债”的法务边界；银行回单按 `实收 + 通道费 = 应付打款额` 还原真实跨境电汇（OUR/SHA 扣费）对账逻辑。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：
  - 由 `core/schema.py::migrate_schema` 在服务启动阶段统一驱动，**全程零 `DROP TABLE`**（仅 `/admin/reset` 测试重置接口允许清库）。
  - 通过 `ensure_table` 先执行 `CREATE TABLE IF NOT EXISTS`，再读取 `PRAGMA table_info(table)` 动态比对列集合，对第 2、3 轮新增列（如 `orders` 上的 `coupon_usage_json`、`initial_settlement_json`、`refund_progress_json`、`comm_base_net`、`platform_comm_net`、`agent_comm_net`，以及 `ledger_entries` 上的 `store_id`、`tax_breakdown_delta_json`、`country`）执行幂等 `ALTER TABLE ... ADD COLUMN`。
  - 通过 `schema_migrations` 版本表（`R1_001` → `R2_001` → `R3_001`）执行一次性在线无损数据回填（自动从 `orders`、`org_changes`、`settlement_rules` 为前序轮次老总账回填 `store_id`、`tax_breakdown_delta_json` 与 `country`）；同时在 `core/refunds.py::_ensure_baseline_and_progress` 与 `core/contracts_brackets.py::extract_r1_compatible_order_commissions` 中内置老单在线基线重建逻辑，确保第 1 轮落盘的老订单在第 2、3 轮可直接执行多次部分退款、争议仲裁、过户承债、关账校验与跨年返点重算。
- **动态规则与协议覆盖及双时间线（`effective_from` × `recorded_at` / `as_of`）设计**：
  - 所有主数据与状态变迁（`org_changes`、`store_status_events`、`rider_versions`、`settlement_rules`、`contract_overrides`、`fx_rates`、`order_state_events`、`account_events`、`campaign_usage_events`、`out_of_order_log`）均采用**追加写（Append-Only）双时间线模型**，全部时间戳统一经 `core/utils.py::parse_iso_ts` 转为 UTC 微秒整数比较，绝不依赖宿主机墙上时钟 `datetime.now()`。
  - 实时读（`as_of=None`）直接命中 `accounts`、`campaigns`、`orders` 物化快照；历史时点穿越读（`?as_of=`）按 `recorded_at_ts <= as_of_ts` 精确重放状态与资金池流水。
- **模块拆分与刻意不做的过度抽象**：
  - 按清结算业务子域拆分为 `db.py`（连接池与故障钩子）、`app.py`（轻薄 HTTP 路由门面）及 `core/` 下 11 个高内聚模块：`utils.py`、`schema.py`、`org_rider.py`、`rules.py`、`accounts.py`、`orders.py`（R1 基础核心），`campaigns.py`、`contracts_brackets.py`、`refunds.py`、`risk_vas.py`、`reports.py`（R2 营销风控报表扩展），`periods.py`、`fx_transfer.py`、`treasury.py`、`recalculation.py`（R3 全球司库与封账扩展）。
  - 刻意不引入自研 ORM、反射框架或复杂事件总线中间件，保持显式参数化 SQL 与纯函数式金额演算，便于财务逐行审计。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：
  - SQLite 单库本质是单写多读模型。若直接让数十个 HTTP 线程裸抢 SQLite `BEGIN IMMEDIATE`，未抢到锁的线程会落入 SQLite C 层 `sqliteDefaultBusyCallback` 的 10ms~100ms 退避睡眠，造成严重尾延迟抖动。
  - 我们在 `db.py::DatabaseManager` 中采用 **进程内 `_write_lock`（`threading.RLock`）串行包裹 `BEGIN IMMEDIATE` 写事务 + WAL 模式无锁并发 `read_conn()` 读通道**：写线程在事务内先读取最新数据库状态（`campaigns.budget_used`、`accounts` 可用余额与 `debt_balance`、`bound_coupons.status`），校验通过后立即扣减并 `COMMIT`，锁释放瞬间由操作系统条件变量微秒级唤醒下一等待写线程，既从根源上 100% 杜绝了并发抢券超支、并发提现透支与幂等竞态，又彻底消除了 `SQLITE_BUSY` 锁等待毛刺。
- **数据库索引与高频查询抑制设计**：
  - `DatabaseManager` 内置 `queue.LifoQueue` 线程安全连接池，仅在首次初始化时设置 `PRAGMA journal_mode=WAL`，消除逐请求重复建连与打开文件句柄开销。
  - 针对核心查询路径建立联合覆盖索引（如 `idx_org_changes_node_ts`、`idx_rules_country_eff`、`idx_orders_merch_period`、`idx_orders_release`、`idx_ledger_country_period`、`idx_account_events_asof`、`idx_wd_entity_status`）；在 `export_audit_snapshot` 等批量报表中预加载币种精度与状态表字典，全面消除循环内 N+1 查询。
- **多步写链路中途故障注入与原子回滚保障**：
  - `db.py::TrackedCursor` 与 `DatabaseManager.transaction` 原生拦截 `X-Fault-After-Writes: <N>`（在第 `N+1` 次写操作前抛 `FaultInjectedError`）与 `X-Fault-Inject: <STAGE>`（在完成至少 1 次真实写入脏页后、第 2 次写入或 `COMMIT` 前自动抛 `FaultInjectedError`），外层 `transaction()` 捕获任何异常后立即执行 `ROLLBACK` 并归还干净连接；银行水单批次在 `atomic=false` 模式下采用 SQLite `SAVEPOINT` 实现单条隔离回滚，在 `atomic=true` 或故障注入下整批原子回滚。
- **已知工程边界与局限**：
  - 进程内写锁配合 SQLite WAL 针对单实例多线程部署做了极致优化；若未来演进为多容器多进程共享网络存储架构，需迁移至 PostgreSQL 等支持行级 `SELECT ... FOR UPDATE` 的客户端/服务器数据库。
  - 银行水单无单号自动凑单采用带后缀和剪枝与死状态记忆化的精确子集和搜索（`core/treasury.py::_find_exact_payout_subset`），在单主体常规待核销提现队列规模下为亚毫秒级，若极端场景下同一主体积压数千笔未核销提现且无匹配子集，最坏搜索空间会随状态数增长。
  - 汇率查询按直接报价对 `(base_currency, quote_currency)` 匹配，未做跨第三币种（如经 USD 中转）的隐式三角套算，以避免未经司库授权的交叉点差失真。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **五方总账守恒断言与多次部分退款累计目标轧差零尾差归零**：每笔总账写入前强制校验 `merchant + platform + agent + rider + tax == customer_cash`；部分退款按未退比例计算目标留存余额求差，经任意多笔 `ORDER_ABORTED` 累计退满 100% 时五方净额全部精确收敛为 `0.00`。 | `core/orders.py::_append_ledger_entry`<br>`core/refunds.py::_execute_single_refund` | 运行 `python tests_self_verify.py`（第 3 节 3 笔畸零金额拼满 100% 退单后断言五方净额全为 `0`）及 `GET /api/v1/audit/snapshot` 全量分录守恒核验 |
| C2 | **三轮 SQLite 零删表在线平滑升级与前序老单基线无损重建**：启动时通过 `PRAGMA table_info` + `ALTER TABLE ADD COLUMN` 动态补齐 R2/R3 新增列并执行 `R2_001`/`R3_001` 数据回填；对缺少新字段的 R1 历史老单在线反推初始行税额与佣金基线，支持直接对老单退款、阶梯清算与封账。 | `core/schema.py::ensure_table`、`migrate_schema`<br>`core/refunds.py::_ensure_baseline_and_progress`<br>`core/contracts_brackets.py::extract_r1_compatible_order_commissions` | 运行 `python tests_self_verify.py`（`_seed_legacy_r1_db` 预置旧版表结构后拉起终局服务验证在线升级与业务闭环） |
| C3 | **营销预算池与账户提现高并发串行写锁防超扣及五资金池穿仓欠款自动冲抵**：进程内 `_write_lock` 串行包裹 `BEGIN IMMEDIATE` 原子校验并扣减 `budget_used` 与 `available_balance`；超扣差额自动转入 `debt_balance`，并在后续担保释放、退汇入账及 `debt/clawback` 时第一顺位自动冲抵欠款。 | `db.py::DatabaseManager.transaction`<br>`core/campaigns.py::reserve_order_coupons`<br>`core/treasury.py::request_withdrawal`<br>`core/accounts.py::apply_settled_deduction_with_debt`、`apply_settled_credit_repaying_debt` | 运行 `python tests_self_verify.py`（第 4 节 15 线程并发抢 5 份预算池额度，严格断言 5 笔 `200`、10 笔 `409`、零超支） |
| C4 | **双模式门店并购过户链式追责、会计封账保护与跨期自动寻址追溯重算**：`ASSUME_LIABILITIES` 原子迁移在途 `PENDING` 款并将交割后退款、争议扣罚及年度重算归属受让商家（`CLEAN_CUTOFF` 保持原商家隔离）；已封账期间严禁写入，所有跨期事件及 `rebates/recalculate` 自动顺延路由至首个未关账会计月。 | `core/fx_transfer.py::transfer_store_ownership`、`resolve_post_event_liability_owners`<br>`core/periods.py::close_period`、`resolve_posting_period`<br>`core/recalculation.py::recalculate_annual_rebates` | 运行 `python tests_self_verify.py`（封账 `2026-01` + `ASSUME_LIABILITIES` 过户 `S_1` 至 `M_2` + `rebates/recalculate` 验证自动路由至 `2027-01` 且返点归属 `M_2`） |
| C5 | **多链路乱序事件暂存自动补偿（完单/取消/退款/银行水单凑单）与中途故障注入原子回滚**：早到 `complete`/`cancel`/`refund` 及无单号/早到银行回单自动暂存并在前置单据到达时同事务补偿配平；`X-Fault-After-Writes` 与 `X-Fault-Inject` 在真实脏页写入中途抛错触发完整 `ROLLBACK`。 | `core/orders.py::create_order`、`complete_order`<br>`core/refunds.py::refund_order`、`drain_pending_refunds_for_order`<br>`core/treasury.py::reconcile_bank_statements`、`_try_compensate_unmatched_statements`<br>`db.py::_before_sql`、`DatabaseManager.transaction` | 运行 `python tests_self_verify.py`（第 2 节乱序 `complete` 早于 `create` 暂存汇合 + `X-Fault-After-Writes: 2` 与 `X-Fault-Inject` 返回 `500` 且查单 `404` 零残留） |
