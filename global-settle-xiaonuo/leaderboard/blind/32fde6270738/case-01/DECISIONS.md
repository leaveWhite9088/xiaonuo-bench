# 业务歧义决策与三轮演进架构说明（DECISIONS）

> **填写须知（计入 D 层 30 分核心盲评依据）**：
> 1. 请在全部三轮（38 个接口）收尾打包前如实完成本文档；**严禁留空，更严禁吹嘘代码中并未真正实现的特性**。
> 2. 独立评委将重点核查你的**跨单耦合财务逻辑、三轮在线表结构平滑演进质量、模块边界整洁度**，并逐条对照源码验证第 4 节的 **5 条核心声明**（一旦发现 ≥2 条吹牛不符，D3 直接封顶严扣）。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. **券分摊范围与余数守恒**：绑定营销活动的补贴券仅在满足 `allowed_categories` 限制的合格商品明细行间，按各行折前金额权重通过 `utils.allocate_proportional`（最大余数法）精确分摊；不绑定特定活动的内联通用商家券在全单明细行间按权重分摊，确保各行分摊之和恒等于券面结算币种折算额。
  2. **价内税（`INCLUSIVE`）与价外税（`EXCLUSIVE`）计税口径**：顾客实付商品基数统一按扣除全额券面折扣后的各行顾客应付额计算：价内税模式下各行税额为 `cust_payable - cust_payable / (1 + tax_rate)`，不含税顾客实付净额为 `cust_payable - line_tax`；价外税模式下各行不含税顾客实付净额即折后行价，若下单显式传入 `tax_charged` 则在理论分类税额基础上按比例对齐实收税额，保证税务科目与顾客现金流严格闭合。
  3. **有效抽成基数（`comm_base`）**：平台与代理商联合出资的补贴属于外部引流获客投入，不应冲减商家的技术服务费计费基数；仅商家自担折扣（`merchant_discount`）会降低商家真实商品净收入。因此每行有效不含税抽成基数定义为“顾客折后不含税实付净额 + 平台补贴份额 + 代理补贴份额”（等价于折前不含税商品原值扣除商家自担折扣），平台与代理的基础佣金在各自扣减自身承担的营销补贴额后入账。
- **商业与税务理由**：
  - 多国增值税/消费税法规（如欧盟 VAT 与日本消费税）要求折扣直接减少向消费者开具的应税对价基数，按顾客折后实付计税可避免虚增销项税；同时将平台/代理补贴还原进商家抽成基数，防止大促期间平台既掏补贴又少收佣金的“双重失血”，符合外卖与本地生活清结算行业惯例。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. **四阶段取消×三方责任矩阵（`orders._settle_cancellation`）**：
     - `BEFORE_ACCEPT`（接单前）：全额退还顾客（清结算分录全科目为 `0`），并调用 `campaigns.restore_coupons_on_before_accept_cancel` 释放单次绑定券状态为 `ISSUED`、冲回活动已用预算 `budget_used`。
     - `PREPARING`（备餐中，已产生物料损耗但骑手未取餐）：若为 `CUSTOMER` 责任，按规则 `cancellation_fee_rate`（默认 `0.30`）收取备餐违约金（按原单有效税率计提税费后，净额按原单佣金比例切分给平台、代理与商家，骑手为 `0`）；若为 `MERCHANT` 或 `PLATFORM` 责任，全额免收顾客费用。
     - `PICKED_UP` / `DELIVERING`（配送履约中）：若为 `CUSTOMER` 责任，按阶段违约比例（`PICKED_UP` 默认 `0.70`、`DELIVERING` 默认 `1.00`，支持规则 `ext_config` 覆盖）收取商品餐损并全额保留顾客配送费，骑手获得阶段配送费（`PICKED_UP` 付基础加夜间补贴、`DELIVERING` 全额兑付配送薪酬）；若为 `MERCHANT` 责任，顾客全额免付，但已出勤骑手的阶段薪酬由违约商家承担（商家记负值、骑手记正值、五方和为 `0`）；若为 `PLATFORM` 责任，顾客全额免付，骑手阶段薪酬与商家备餐补偿由平台兜底承担。
  2. **售后退款三类责任划分与累计轧差归零（`refunds.apply_refund_on_completed_order`）**：
     - `GOODWILL`（平台善意安抚）：不动商家、代理、骑手与税务分账，退款成本 `100%` 由 `PLATFORM` 承担。
     - `FOOD_QUALITY` / `MISSING_ITEM` / `MERCHANT_DELAY`（商家履约瑕疵）：商品部分按累计退款比例同比例退还分类税额、冲回平台与代理净佣金（含补贴冲回）；但骑手已完成真实配送履约，**骑手配送收入一分不扣**，退还给顾客的配送费全部由违约商家承担。
     - `ORDER_ABORTED`（履约中止退单）：商品部分按比例冲回税额与佣金，配送部分按累计退运费比例同步冲回骑手配送费与平台运费差额。
     - **零尾差累计轧差法**：每次部分退款均读取 `order_refunds` 全部前序记录，先计算“截至本次的累计目标应退税额/佣金/骑手额”，再减去“历史已冲回累计额”得到本次增量；当全部明细行与配送费累计退满 `100%`（`all_items_100`）时，强制锁定累计冲回目标精确等于原单初始入账值。
- **商业理由与权衡**：
  - 独立按次四舍五入在连续 3 次（如 `33.33% + 33.33% + 33.34%`）部分退款时必然产生 `0.01` 尾差残留；采用累计目标轧差并在 `100%` 边界精确锁死，彻底消除了多税率多明细行分次退单的尾差漂移，同时保护无过错骑手不因商家餐品问题被扣血汗钱。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. **超额累进分段计费（`rules.compute_progressive_commission`）**：严格采用类似个人所得税的区间切片算法 `[seg_low, seg_high)`，仅对落入各档位区间的增量净成交额适用对应 `platform_rate` 与 `agent_rate`，绝不在跨档瞬间对存量成交额跳档全额计费；仅年度达标返点（`annual_rebate_tiers`）按业务定义取满足 `min_annual_gmv <= 全年有效净成交额` 的最高一档 `rebate_rate` 全额返还。
  2. **退单跌破门槛与月度/年度重算幂等求差**：实时完单按当时累计有效抽成基数渐进计佣；当后续发生售后退款冲减有效基数、乱序补单或专属协议回溯生效时，`orders.settle_brackets_api`（`#25`）与 `periods_audit.recalculate_rebates_api`（`#37`）分别基于 `merchant_period_bracket_adj` 与 `merchant_annual_recalc_adj` 追踪已入账调整累计值，按“最新重算目标净佣金（扣年度返点后） - 已入账全量净佣金”幂等生成增量 `ADJUSTMENT` 分录。
  3. **三桶结算资金池与穿仓欠款自动冲抵（`accounts.py` + `risk_vas.clawback_debt_api`）**：
     - 担保释放（`PENDING -> RELEASED`）资金严格分布在互斥三桶之一：`settled_balance`（在池已结算现金）、`pending_withdrawal`（提现申请已受理待银行回单核销）、`withdrawn_total`（银行水单已核销打款）。
     - 争议冻结金额 `frozen_balance` 仅作为提现留置权约束 `available_balance = max(0, settled_balance - frozen_balance - debt_balance)`，不虚增穿仓欠款；当退款、争议罚没、增值服务扣费或银行退汇费扣减时，优先扣减真实在池的 `settled_balance`（在途订单退款则先扣该单未释放 `escrow`），不足部分自动记入 `debt_balance`。
     - 任何正向已结算资金流入（新单担保到期释放、正向阶梯/返点调增、退汇本金重入池）均优先自动冲抵存量 `debt_balance`，剩余净额再进入 `settled_balance`；主动追偿接口 `#24 debt/clawback` 先清扫可用 `settled_balance`，若仍有欠款则按 `maturity_ms ASC, order_id ASC`（FIFO）依次划扣该商家名下 `PENDING` 在途订单的 `escrow_merchant`。
- **商业理由与权衡**：
  - 将争议冻结做成留置权而非直接扣减 `settled_balance`，避免了“冻结期间发生其他扣款误造幽灵欠款、争议驳回解冻后同时出现正余额与正欠款”的账务悖论；FIFO 划扣最快到期的在途担保款则最大限度缩短平台坏账敞口周期。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. **双模式门店并购过户（`transfers.transfer_store_api` & `resolve_order_liability_owner`）**：
     - 两种模式均通过双时间线组织变更日志 `org_changes` 将 `effective_from` 之后的新订单归属切换至 `new_merchant_id` 及其上级代理 `new_agent_id`。
     - `CLEAN_CUTOFF`：交割前已下单的历史老订单（`ordered_ms < effective_ms`）完全隔离，其未释放担保款、交割后才发生的售后退款、订单关联争议扣罚以及年度返点重算一律保留在原发生商家 `merchant_id_occ` 与原代理 `agent_id_occ`。
     - `ASSUME_LIABILITIES`：交割时立即将该门店名下所有处于 `PENDING` 状态的在途订单 `escrow_merchant` 从原商家 `pending_balance` 平移至 `new_merchant_id`（更新 `orders.escrow_holder_merchant_id` 并记入 `account_movements` 支持 `as_of` 回溯），后续 `settlements/release` 直接释放进新商家结算池；交割生效后（`event_ms >= effective_ms`）针对历史老订单新发生的售后退款与关联争议扣罚由 `new_merchant_id` 及 `new_agent_id` 承接；年末 `#37 rebates/recalculate` 时将该门店全年订单整体并入 `new_merchant_id` 核算，同时通过 `occ_month_groups` 按比例继承交割前原商家在 `#25` 已结算的月度阶梯调整额，确保平台总佣金不重不漏。
  2. **跨币种锁汇、提现点差、水单凑单与退汇冲正（`treasury.py`）**：
     - 跨币种订单在 `fx_rate: null` 时自动锁定不晚于 `ordered_at[:10]` 最新生效牌价中间价 `rate` 存入 `orders.fx_rate_used`；后续售后退款在 `fx_rate: null` 时强制沿用 `orders.fx_rate_used` 折算，消除跨期汇率波动导致的超退或汇兑敞口。
     - 跨币种提现（`payout_currency != currency`）按 `effective_rate = rate * (1 - spread_bps / 10000)` 扣除点差并按 `ROUND_HALF_UP` 量化至打款币种精度；同币种提现不收点差。
     - 银行回单核销校验公式为 `paid_amount + bank_fee == sum(payout_amount)`；未传 `withdrawal_ids` 时，在主体同打款币种的 `PENDING` 提现单集合中按 `(requested_ms, recorded_ms, seq, withdrawal_id)` 确定性顺序运行整数最小货币单位动态规划（`_find_deterministic_subset`）自动凑单；若指定提现单尚未到达或凑单暂未命中则暂存为 `UNMATCHED`，并在新提现单到达时通过 `_replay_unmatched_bank_statements` 自动补偿核销。
     - 银行退汇（`#34`）支持冲正 `PENDING` 或 `RECONCILED` 提现单，将原结算币种本金退回结算池（优先抵扣存量欠款），再扣减原币 `return_fee` 并生成 `BANK_RETURN_FEE` 总账分录（对应主体记 `-return_fee`，`customer_cash_delta` 记 `-return_fee`，严格保持五方守恒）。
- **商业理由与权衡**：
  - 银行通道费从打款总额内扣（实付 `paid_amount` + 通道费 `bank_fee` = 提现单应付总额 `payout_amount`）是跨境电汇（SWIFT SHA/BEN）标准对账逻辑；退汇手续费作为外部银行刚性扣款同步减少主体权益与外部现金池净流量，保证了全科目复式总账的五方恒等式不被破坏。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略（如何保证不删表、不丢老数据且支持老单新退）**：
  - `schema.init_schema` 全程严守**零 `DROP TABLE`、零破坏性重建**原则：所有表均采用 `CREATE TABLE IF NOT EXISTS`，对跨轮演进扩展的历史核心表（`orders`、`settlement_rules`、`account_movements`、`disputes`）统一通过 `schema.ensure_column` 先读取 `PRAGMA table_info(table)`，仅对缺失列在线执行 `ALTER TABLE ... ADD COLUMN`（附安全默认值）。
  - 针对三轮连续挂载同一 SQLite 库的平滑升级场景，`init_schema` 内置幂等数据回填：为 Round 1 老订单补齐 `settled_period`、`posting_period` 与 `escrow_holder_merchant_id = merchant_id_occ`，为 Round 2 未决争议补齐 `frozen_merchant_id = merchant_id`，并将前序轮次遗留的 `pending_order_events` 与 `pending_refund_events` 增量同步至 `ooo_lifecycle_log`。
  - 针对 Round 1 已完结老订单尚无 Round 2 逐行快照字段（`settlement_snapshot_json = '{}'`）的问题，`orders._get_or_reconstruct_snapshot` 在老单首次遭遇 Round 2/3 部分退款、阶梯清算或年度返点重算时，动态依据老单锁定的 `rule_id_used`、`lines_json` 与 `fx_rate_used` 无损重构明细级计税与抽成快照，使 Round 1 老单在 Round 2/3 下可任意分次退款、过户承债与跨年重算。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：
  - 规则解析统一封装在 `rules.find_active_rule` 与 `rules.resolve_effective_terms` 中，严格遵循 **`STORE` 专属协议 > `MERCHANT` 专属协议 > 国家通用规则** 的三级覆盖优先级，同时支持 `at_ms`（业务发生有效区间 `[effective_from, effective_to)`）与 `as_of_ms`（系统知晓截断 `published_ms / recorded_ms <= as_of_ms`）双时间轴过滤。
  - 全系统所有核心实体与资金流（`org_changes`、`store_status_events`、`rider_versions`、`orders`、`ledger_entries`、`account_movements`、`campaign_usages`、`withdrawals`、`bank_statements`、`closed_periods`、`ooo_lifecycle_log`）均同时持久化业务时间（`occurred_at / effective_from`）与入库知晓时间（`recorded_at / recorded_ms`），使 `#02`、`#06`、`#11`、`#12`、`#14`、`#18`、`#22`、`#26`–`#28`、`#30`、`#36`、`#38` 全部只读查询均支持精确到毫秒的 `?as_of=` 时光机快照重建。
- **模块拆分与刻意不做的过度抽象**：
  - 全仓按领域职责拆分为 15 个高内聚模块：`app.py`（HTTP 网关与路由分发）、`db.py`（连接池、读写锁、SQL 计数与故障注入探针）、`schema.py`（三轮幂等迁移）、`utils.py`（`Decimal` 量化与最大余数分摊）、`errors.py`（结构化异常）、`auth_org.py`（双时间线组织树与 RBAC）、`rules.py`（多级规则与超额累进引擎）、`accounts.py`（三桶资金池、流水与总账守恒及封账路由）、`campaigns.py`（活动预算池与券核销退回）、`orders.py`（建单、完单、取消、担保释放与阶梯清算）、`refunds.py`（多税率累计轧差退款）、`risk_vas.py`（争议冻结仲裁、增值服务与 FIFO 追偿）、`transfers.py`（双模式门店并购过户）、`treasury.py`（汇率点差、并发提现、水单 DP 凑单与退汇冲正）、`periods_audit.py`（期间封账、年度追溯重算与总部审计快照）、`reports.py`（组织账本、骑手账单与税票预览）。
  - 刻意不引入自定义 ORM、反射依赖注入容器或事件总线中间件，直接以显式 `sqlite3.Connection` 事务上下文串联纯函数式 `Decimal` 算账逻辑，既消除了框架层隐藏状态，又让每一笔分录的来龙去脉一目了然。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计（营销活动预算池、可用余额提现、并发退单与冻结交叉冲突）**：
  - `db.DatabaseManager.transaction` 采用进程级可重入互斥锁 `_write_lock` 配合 SQLite `WAL` 模式下的 `BEGIN IMMEDIATE` 写事务，确保在多线程高并发抢券下单（`#07`）、并发提现（`#32`）、并发部分退款（`#17`）与争议冻结/追偿（`#20`–`#24`）进入临界区前即获取排他写快照：先在事务内读取最新 `campaigns.budget_used`、`bound_coupons.status` 或 `accounts` 的 `settled_balance / frozen_balance / debt_balance`，完成精确 `Decimal` 校验与扣减后再原子提交，从根源杜绝 TOCTOU 竞态超发、余额穿仓成负数或单张优惠券双花。
- **数据库索引与高频查询抑制设计**：
  - 读写连接分离：写事务复用持久化长连接 `_write_conn`（省去每次请求建连与 PRAGMA 初始化开销），并发只读请求通过线程本地连接池 `threading.local` 复用 `query_only=ON` 只读连接。
  - 针对高频扫描路径在 `schema.py` 建立了覆盖复合索引，包括 `idx_orders_release(country, funds_stage, maturity_ms)`、`idx_orders_merchant_period(merchant_id_occ, status, settled_period)`、`idx_ledger_country_period(country, period)`、`idx_acc_mov_asof(entity_id, currency, recorded_ms, seq)`、`idx_withdrawals_entity_pending(entity_id, payout_currency, status, requested_ms)` 及 `idx_fx_lookup(base_currency, quote_currency, effective_date DESC, recorded_ms DESC)`，避免全表扫描与 N+1 循环查询。
- **多步写链路中途故障注入与原子回滚保障**：
  - `db.TrackedConnection` 包装底层 SQLite 连接，在每条写 SQL（`INSERT / UPDATE / DELETE / REPLACE`）执行前递增请求级写计数器并检查 `X-Fault-After-Writes` 阈值；同时在各业务写链路关键阶段埋设 `check_stage_fault` / `check_any_stage_fault` 响应 `X-Fault-Inject` 请求头。
  - 一旦触发故障注入抛出 `FaultInjectedError`，`DatabaseManager.transaction()` 立即捕获并执行 `conn.rollback()`，整笔请求期间已写入的订单、券核销、账户变动、水单与总账分录 `100%` 原子回滚，网关返回 `500` 且绝不污染幂等键或内存状态；对于 `#33 bank-statements` 的 `atomic=false` 模式，则通过逐条 `SAVEPOINT sp_bstmt_i` 实现坏单局部回滚、好单正常提交。
- **已知工程边界与局限（诚实披露加分）**：
  1. 当前写并发控制基于单机进程内 `_write_lock` + SQLite `BEGIN IMMEDIATE` 串行化写事务，在单机 benchmark 下可提供严格可串行化隔离与极低锁冲突开销，但若水平扩展至多机无共享集群，需迁移至支持行级锁（`SELECT ... FOR UPDATE`）的关系型数据库（如 PostgreSQL）。
  2. `#33` 银行水单无单号自动凑单采用以最小货币单位整数为状态的动态规划（`treasury._find_deterministic_subset`），在同一主体单币种未核销提现单规模处于百笔级以内时毫秒级精确求解；若极端场景下单一主体堆积数万笔未对账小额提现且水单金额极大，DP 状态空间会随目标金额增长，生产超大规模场景可叠加按账龄窗口剪枝或金额上限阈值保护。

---

## 4. 五条可核验的核心实现声明（必核项）

> 请填写 **5 条你在源码中真实落地的硬核机制声明**，指明**具体源码文件名与函数/类名**。

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **全科目五方守恒硬校验与多次部分退款零尾差轧差**：全系统唯一总账写入入口强制采用 `Decimal` 校验 `merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta == customer_cash_delta`（违背即抛 `500 LEDGER_CONSERVATION_BROKEN`）；多次部分售后退款基于历史已退记录执行累计目标轧差，在 `100%` 全退边界精确锁死初始分账额，实现零尾差归零。 | `accounts.py`：`append_ledger_entry`<br>`refunds.py`：`apply_refund_on_completed_order`<br>`utils.py`：`quantize_amount`, `allocate_proportional` | 执行多税率含券订单分次退款及跨币种 `100%` 全额退款，调用 `/explain` 与 `/audit/snapshot` 验证全部分录五方恒等且全退后六项 `net_splits` 精确为 `0.00`。 |
| C2 | **三轮零删表在线平滑迁移与老单动态快照重构**：`init_schema` 全程无任何 `DROP TABLE`，通过 `PRAGMA table_info` 检测缺失列执行 `ALTER TABLE ... ADD COLUMN` 并幂等回填前序轮次辅助列与乱序日志；对缺少逐行快照的 Round 1 老订单，按锁定的历史规则动态重构明细快照，无损支持老单跨轮退款、争议、过户与重算。 | `schema.py`：`init_schema`, `ensure_column`<br>`orders.py`：`_get_or_reconstruct_snapshot` | 在同一 SQLite 库文件上不执行 `/admin/reset`，依次启动 R1 快照、R2 快照与 R3 终局服务，对 R1 老单执行跨轮释放、部分退款、争议解冻判罚及年度重算并核对余额连续性。 |
| C3 | **高并发排他写事务防超扣与三桶资金池/穿仓欠款自动冲抵**：基于 `_write_lock` + SQLite `BEGIN IMMEDIATE` 保护活动预算扣减与提现可用余额校验；严格维护 `available_balance = max(0, settled_balance - frozen_balance - debt_balance)`，拒绝欠款主体或超额提现返回 `409`，正向入池资金自动优先清偿 `debt_balance`，主动追偿按 `maturity_ms ASC` FIFO 划扣在途担保款。 | `db.py`：`DatabaseManager.transaction`<br>`campaigns.py`：`redeem_and_allocate_coupons`<br>`accounts.py`：`compute_available_balance`, `apply_settled_delta`<br>`treasury.py`：`request_withdrawal_api`<br>`risk_vas.py`：`clawback_debt_api` | 启动 20 线程并发抢券与 20 线程并发提现压测，验证成功笔数严格受限于预算/可用余额上限、零负余额穿仓，并验证欠款主体提现返回 `409` 及退汇/追偿抵债链路。 |
| C4 | **双模式门店并购过户与封账期间链式自动顺延重算**：完整区分 `CLEAN_CUTOFF` 与 `ASSUME_LIABILITIES`（承债过户即时迁移 `PENDING` 担保款，并将交割后历史老单退款、争议扣罚与年度重算并入新商家）；关账后在总账底层从 `max(natural_period, recorded_period)` 起链式寻址首个未关账月落账，驱动无目标月入参的 `#37` 年度重算自动落入开放期间并幂等求差。 | `transfers.py`：`transfer_store_api`, `resolve_order_liability_owner`<br>`accounts.py`：`resolve_posting_period`, `append_ledger_entry`<br>`periods_audit.py`：`close_period_api`, `recalculate_rebates_api` | 分别以两种模式过户门店后验证 `PENDING` 余额迁移、交割后退单/争议扣款归属；连续封存 `2026-01`、`2026-02` 与 `2027-01` 后触发迟到扣费与 `#37` 年度重算，验证已封账月条数冻结且自动顺延至开放月。 |
| C5 | **多阶段乱序暂存自动补偿、DP 凑单核销与中途故障注入原子回滚**：支持早到完单/取消、早到退款及早到银行水单（含无单号最小单位整数 DP 子集凑单）暂存并在前序单据到达时自动回放核销，同步记录双时间线 `ooo_lifecycle_log`；通过 `TrackedConnection` 写语句计数拦截 `X-Fault-After-Writes` 与阶段故障头，异常时整笔事务无残留回滚。 | `orders.py`：`create_order_api`, `complete_order_api`<br>`treasury.py`：`reconcile_bank_statements_api`, `_find_deterministic_subset`, `_replay_unmatched_bank_statements`<br>`db.py`：`TrackedConnection`, `check_any_stage_fault`<br>`periods_audit.py`：`get_audit_snapshot_api` | 先投递 `withdrawal_ids` 水单验证 `/audit/snapshot?as_of=` 展示 `pending_out_of_order`、后补提现单验证自动 `RECONCILED`；注入 `X-Fault-After-Writes: 1` 与 `atomic=true` 非法明细验证 `100%` 回滚且重试幂等通过。 |
