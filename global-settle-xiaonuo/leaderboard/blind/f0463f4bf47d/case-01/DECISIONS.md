# 业务歧义决策与三轮演进架构说明（DECISIONS）

> **填写须知（计入 D 层 30 分核心盲评依据）**：
> 1. 请在全部三轮（38 个接口）收尾打包前如实完成本文档；**严禁留空，更严禁吹嘘代码中并未真正实现的特性**。
> 2. 独立评委将重点核查你的**跨单耦合财务逻辑、三轮在线表结构平滑演进质量、模块边界整洁度**，并逐条对照源码验证第 4 节的 **5 条核心声明**（一旦发现 ≥2 条吹牛不符，D3 直接封顶严扣）。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. **品类限定与按原价比例分摊闭合**：在 [`settlement_engine.py`](settlement_engine.py) 的 `calculate_order_settlement` 中，先按各商品行 `unit_price * qty * fx` 归集各品类原始小计 `cat_raw_subtotals`。若优惠券（或所属活动池）配置了 `allowed_categories`，则仅在命中的正金额品类间按原价占比分摊总折扣 `disc` 与商家自担折扣 `m_disc = disc - p_sub - a_sub`；未配置则在全部正金额品类间分摊。分摊采用 `ROUND_HALF_UP` 定点量化至目标结算币种精度 `currency_decimals`，分摊尾差统一闭合并入原始金额最大的合作品类，确保各品类分摊折扣之和严格等于券面总折扣。
  2. **税基与抽成基数隔离**：商家自担部分（`merchant_ratio`）直接冲减商品成交对价，形成各品类有效税基 `cat_eff_subtotals = cat_raw_subtotals - cat_merch_disc`。含税模式（`INCLUSIVE`）下从 `cat_eff_subtotals` 中按 `rg - round(rg / (1 + r))` 剥离内含税；价外税模式（`EXCLUSIVE`）下按 `cat_eff_subtotals * r` 计税（若订单显式传入 `tax_charged`，则优先采信外部实收税额并将尾差校准至最大品类）。抽成基数默认取**扣除商家自担券后的不含税商品净额**（`NET_AFTER_MERCHANT_DISCOUNT`），同时支持通过规则 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 切换为按折扣前原始不含税商品额计佣。
  3. **活动预算占用边界**：在 [`order_service.py`](order_service.py) 的 `_resolve_and_reserve_coupons` 中，仅将**平台补贴 + 区域代理补贴（`p_sub + a_sub`）**计入营销活动池的 `budget_used`，商家自担让利不消耗平台营销预算池。
- **商业与税务理由**：在跨境电商与外卖税务合规（如欧盟 VAT）中，商家自身让利属于商业折扣，依法直接冲减应税销售额与销项税基；而平台与代理出资的联合补贴属于第三方代顾客支付（Tender），不减少商家实际收到的商品对价，因此既不应缩减国家税基，默认也不应降低平台对商家的抽成基数。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. **分阶段取消责任矩阵**：
     - `BEFORE_ACCEPT`（接单前）或 `fault_party == "PLATFORM"` 或商家在骑手取餐前取消：五方分账及税款全部归零；且当订单在 `BEFORE_ACCEPT` 取消时，自动调用 `_revert_order_coupons_on_nonfault_cancel` 将单次绑定券恢复为 `ISSUED` 并向活动池退回已占用的 `subsidy_consumed`。
     - `fault_party == "MERCHANT"` 且 `stage == "RIDER_PICKED_UP"`：顾客全额退回（`customer_paid = 0`），骑手获得不含金牌加成与附加费的基础配送费 `rider_net = +rider_base_fee`，违约商家承担空跑赔付 `merchant_net = -rider_base_fee`，五方总和严格等于 `0`。
     - `fault_party == "CUSTOMER"`：`PREPARING` 阶段扣留 30% 商品额（运费全退，骑手为 `0`）；`RIDER_PICKED_UP` 阶段扣留 50% 商品额及 100% 顾客实付运费（骑手照拿含附加费与金牌加成的全额配送收入，运费差额由平台补贴吸收）。
  2. **多次部分售后退款累计比例轧差与 100% 退满零尾差**：在 [`order_service.py`](order_service.py) 的 `_apply_refund_in_tx` 中，系统查询该订单历史上所有已入账的 `SETTLEMENT` 与 `REFUND` 分录，维护五方及各税种的当前剩余净额：
     - `ORDER_ABORTED`：当累计退还顾客总额达到原单 `customer_paid`（100% 退满）时，直接取当前账本五方及各品类税额的剩余净值相反数（`-cur_m_sum, -cur_p_sum, -cur_a_sum, -cur_r_sum, -cur_t_sum`）作为本次冲回分录，从数学上保证 100% 退满后五方剩余净额精确归零（`"0.00"` 或 `"0"`），绝无 ±1 分钱舍入残留；部分退单时按累计退货率 `r_items` 与累计退运费率 `r_deliv` 计算目标剩余值再与当前剩余值轧差。
     - `FOOD_QUALITY` / `MISSING_ITEM` / `MERCHANT_DELAY`：骑手已完成履约，`rider_delta = 0` 一分不扣；按商品退货率回冲对应税额与平台/代理商品佣金后，通过五方守恒式 `m_delta = c_delta - t_delta - p_delta - a_delta - r_delta` 将未从骑手追回的退还运费窟窿自动归由责任商家承担。
     - `GOODWILL`：税款、商家、代理、骑手均保持 `0` 变动，平台单方承担 `platform_delta = -cur_total_ref == customer_cash_delta`。
- **商业理由与权衡**：多次非整除比例退款（如分三次退 `1/3`）若采用单次独立舍入，必然在最后一次退完后残留尾差死账；采用“累计比例目标剩余值减当前账面净值”的轧差法，并在 100% 退满和单笔五方闭合处以 `merchant_delta` 兜底，可同时保证每笔分录五方守恒与全周期零尾差。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. **超额累进切片计佣**：在 [`settlement_engine.py`](settlement_engine.py) 的 `compute_progressive_commission` 中，针对商家当月已完成且未退的有效抽成基数起点 `start_gmv` 与本单增量 `delta_gmv`，遍历排序后的阶梯区间 `[min_gmv, max_gmv)`，对交集切片 `max(0, min(eff_end, max_g) - max(eff_start, min_g))` 分别乘以对应档位的 `platform_rate` 与 `agent_rate` 后汇总量化。
  2. **跨单退单跌破门槛联动回补**：在 [`risk_report_service.py`](risk_report_service.py) 的 `_recalculate_brackets_for_period_in_tx` 中，按商家汇总该月全部已完单的最终有效净成交额（扣除售后退款回冲的 `net_items_delta`），从 `0` 起重算全月应缴超额累进总佣金，与账本内该月已收/已退及既有调整项的累计佣金（`platform_comm_delta`、`agent_comm_delta`）求差，生成幂等的 `ADJUSTMENT` 分录（`delta_merchant_net = -(delta_platform_net + delta_agent_net)`）。
  3. **多资金池扣减与穿仓欠款追偿顺序**：在 [`account_service.py`](account_service.py) 中：
     - 针对 `PENDING` 在途订单的退款，优先在该单自身的在途批次（`account_lots`）与 `pending_balance` 中冲减；超出该单在途部分再扣减 `settled_balance`，仍不足部分转入 `debt_balance`。
     - 针对已 `RELEASED` 订单的退款、争议罚没（`DISPUTE_PENALTY`）、增值服务费（`VAS_CHARGE`）及阶梯补扣，直接扣减该实体已释放结算池 `settled_balance`；一旦跌破 `0`，负值缺口记入 `debt_balance`（此时 `settled_balance = 0`、`available_balance = 0`）。
     - 追偿恢复顺序：每当 `settlements/release` 批量释放到期在途单、或风控调用 `debt/clawback` 提前结转该商家已满担保期（`occurred_at + settlement_delay_days <= recorded_at`）的在途批次、或发生银行退汇本金退回时，新入账资金优先自动冲抵 `debt_balance`，填平欠款后的剩余部分才恢复为正的 `settled_balance` 与 `available_balance`。
- **商业理由与权衡**：在途担保池（`pending_balance`）属于尚未过担保期的受限资金，平时不应被其他已释放订单的扣款静默吞噬，否则会掩盖已释放池的真实穿仓风险；唯有在到期释放或风控显式触发 `debt/clawback` 时，才将已满担保期的在途款结转冲抵 `debt_balance`。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. **双模式门店并购过户**：在 [`treasury_service.py`](treasury_service.py) 的 `transfer_store` 与 [`org_service.py`](org_service.py) 的 `resolve_liable_merchant_for_store_order` 中：
     - 两种模式均自 `effective_from` 起将组织树中该门店的父节点切换为 `new_merchant_id`，此后新发生订单归属新商家。
     - `CLEAN_CUTOFF`（净资产切割）：过户前老订单的在途批次、过户后发生的售后退款、关联争议罚没及年度返点重算均继续锁定原发生时商家 `merchant_id_at_occurrence`。
     - `ASSUME_LIABILITIES`（承债整体收购）：过户时立即调用 `transfer_pending_lots_for_store` 将该门店下仍处于 `PENDING` 的历史订单商家在途批次与 `pending_balance` 划转至 `new_merchant_id`；过户生效后（事件时间 `>= effective_from`）针对老订单发生的售后退款与关联争议扣罚，责任主体自动路由至 `new_merchant_id` 及其上级代理；年末 `rebates/recalculate` 时将该门店全年订单整体并入 `new_merchant_id` 名下重算累进佣金与年度达标返点。
  2. **跨币种换汇点差与银行回单容差/凑单核销**：
     - 跨境订单在 `order_currency != settlement_currency` 且未传 `fx_rate` 时，自动取不晚于 `ordered_at[:10]` 的最新中间牌价 `rate` 锁定，后续售后退款默认沿用原单锁定汇率。
     - 跨币种提现（`payout_currency != currency`）按 `effective_rate = rate * (1 - spread_bps / 10000)` 扣除点差折算 `payout_amount`。
     - 银行水单对账按 `target_gross = paid_amount + bank_fee` 与提现单 `payout_amount` 比对：指定了 `withdrawal_ids` 但存在未达提现单时暂存为 `UNMATCHED`；未指定 `withdrawal_ids` 时，按申请时间确定性顺序通过 DFS 子集和搜索（`_attempt_match_bank_statement`）自动凑单核销；未命中水单在后续新提现单到达时通过 `_retry_unmatched_bank_statements` 自动触发二次配平。
     - 银行退汇（`bank-return`）将原提现本金从 `pending_withdrawal` 或 `withdrawn_total` 退回已结算池抵扣欠款与 `return_fee`，同时生成 `BANK_RETURN_FEE` 分录（主体记 `-return_fee`，`customer_cash_delta` 记 `-return_fee`，保持五方守恒）。
- **商业理由与权衡**：企业并购中既有资产切割也有承债股权收购，通过 `account_lots` 在途批次级持有人迁移与事件时点责任路由，可在不篡改历史原始 `SETTLEMENT` 分录的前提下，实现承债交割与封账审计的双重一致。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略（如何保证不删表、不丢老数据且支持老单新退）**：
  - 在 [`schema.py`](schema.py) 的 `init_db_schema` 中，所有表均采用 `CREATE TABLE IF NOT EXISTS` 创建，严禁在启动时执行 `DROP TABLE`（仅 `/admin/reset` 测试重置钩子清空库）。
  - 对于跨轮扩展的既有核心表（如 `orders` 新增 `commission_base_amount`、`orig_platform_comm`、`refunded_customer_total` 等列，`ledger_entries` 新增 `platform_comm_delta`、`agent_comm_delta`、`natural_period` 等列），通过 `ensure_column(conn, table, column, col_def)` 先执行 `PRAGMA table_info` 动态探测现有列集合，仅对缺失列执行 `ALTER TABLE ... ADD COLUMN`。
  - 在业务逻辑层（[`order_service.py`](order_service.py) 与 [`risk_report_service.py`](risk_report_service.py)），对第 1 轮已落盘老订单读取新增列为空（`NULL`）时内置了精确代数回退：例如第 1 轮无优惠券老单的初始代理佣金由 `agent_net` 还原，初始平台佣金由 `net_items_amount - merchant_net - agent_net` 精确还原，确保第 1 轮老单在第 2、3 轮可直接发起多次部分退款、争议罚没、门店过户及月度/年度阶梯重算。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：
  - 在 [`org_service.py`](org_service.py) 的 `get_effective_rule_for_order` 中，先按业务发生时间 `at_time` 与系统知晓时点 `as_of`（过滤 `published_at <= as_of`）匹配最新国家规则，再按 **门店专属协议（`STORE`） > 商家专属协议（`MERCHANT`） > 国家通用规则** 的优先级叠加覆盖 `commission_tiers` 与 `settlement_delay_days`。
  - 全部实体状态变更（`org_changes`、`store_status_events`、`rider_changes`、`rules`、`contract_overrides`、`account_movements`、`ledger_entries`）均同时持久化业务生效时间（`effective_from` / `occurred_at`）与系统记录时间（`recorded_at` / `published_at`），使所有带 `?as_of=` 的查询接口均可精确回放历史任意时点的系统知晓状态。
- **模块拆分与刻意不做的过度抽象**：
  - 沙盒代码按单一职责拆分为 8 个清晰模块：[`app.py`](app.py)（HTTP 网关与路由分发）、[`db.py`](db.py)（连接管理、事务锁与故障注入钩子）、[`schema.py`](schema.py)（幂等建表与在线增量迁表）、[`utils.py`](utils.py)（定点数算术与双时间线工具）、[`org_service.py`](org_service.py)（组织树、规则、活动券池、协议、汇率与期间寻址）、[`settlement_engine.py`](settlement_engine.py)（纯函数五方分账、税率剥离与超额累进引擎）、[`account_service.py`](account_service.py)（多资金池账户、在途批次、T+N 释放与欠款追偿）、[`order_service.py`](order_service.py)（订单生命周期、乱序暂存汇合与售后退款）、[`risk_report_service.py`](risk_report_service.py)（争议仲裁、增值扣费、月度阶梯回补与审计报表）、[`treasury_service.py`](treasury_service.py)（门店过户、提现风控、水单凑单对账、退汇、封账与年度重算）。
  - 刻意不引入 ORM 或复杂反射框架，直接采用参数化 SQL 与显式 `Decimal` 定点运算，既消除了抽象层开销，又使每一步账务流转清晰可读。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计（营销活动预算池、可用余额提现、并发退单与冻结交叉冲突）**：
  - 在 [`db.py`](db.py) 的 `DatabaseManager.transaction` 中，结合进程内可重入互斥锁 `self._init_lock` 与 SQLite `BEGIN IMMEDIATE` 事务：多线程并发写请求在进程内互斥排队进入 `BEGIN IMMEDIATE` 事务，彻底消除了 SQLite 多连接争抢 WAL 写锁时的 `SQLITE_BUSY` 退避休眠延迟与锁冲突报错。
  - 营销活动预算扣减（`_resolve_and_reserve_coupons`）与账户提现可用余额校验（`request_withdrawal_in_account`）均在 `BEGIN IMMEDIATE` 原子事务内完成“读取当前已用额度/可用余额 + 边界判定 + 原子更新”，确保高并发抢券绝不超支 `budget_cap`、高并发提现绝不扣穿 `available_balance`。
- **数据库索引与高频查询抑制设计**：
  - 开启 SQLite `WAL` 模式与 `synchronous=NORMAL`，并在 [`schema.py`](schema.py) 中针对高频过滤路径建立复合索引（如 `idx_orders_country_stage`、`idx_orders_merchant_occ`、`idx_ledger_order`、`idx_ledger_period`、`idx_lots_entity`、`idx_acc_mov_entity`、`idx_withdrawals_entity`）。
  - 账户当前余额通过 `accounts` 表物化存储，无 `as_of` 参数的常规余额查询直接走主键 `O(1)` 读取，仅在传入 `as_of` 时回溯 `account_movements` 流水表。
- **多步写链路中途故障注入与原子回滚保障**：
  - 所有写接口全程包裹在单个 `with self.db.transaction(immediate=True) as conn:` 上下文中。
  - [`db.py`](db.py) 的 `TrackedCursor` 在每次 `INSERT/UPDATE/DELETE/REPLACE` 前拦截并统计写次数，一旦达到 `X-Fault-After-Writes` 阈值立即抛出 `FaultInjectedError`；同时各写事务在完成首步写操作后调用 [`utils.py`](utils.py) 的 `maybe_trigger_named_fault` 检查 `X-Fault-Inject` 请求头。异常抛出后由 `DatabaseManager.transaction` 统一捕获并执行 `conn.rollback()`，由网关层返回 HTTP `500`，保证数据库无任何半截脏数据残留。
- **已知工程边界与局限（诚实披露加分）**：
  - 银行水单无单号自动凑单采用基于申请时间排序的深度优先子集和搜索（`_attempt_match_bank_statement`），在常规企业单主体单币种未核销提现单规模（数十至数百笔）下可在亚毫秒级完成匹配；若极端情况下单主体同时积压上万笔未核销提现单且无一命中，DFS 子集搜索可能面临组合分支膨胀。
  - 带 `?as_of=` 参数的历史时点账户余额查询通过按序聚合 `account_movements` 还原，当单一账户累积百万级历史流水时，可通过定期打快照检查点（Checkpoint）进一步优化回溯耗时。

---

## 4. 五条可核验的核心实现声明（必核项）

> 请填写 **5 条你在源码中真实落地的硬核机制声明**，指明**具体源码文件名与函数/类名**。

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **五方总账严格守恒与多次部分退款累计轧差零尾差归零**：单笔结算、取消餐损、售后退款、争议罚没、增值扣费、退汇手续费及阶梯调整分录均严格满足 `merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta == customer_cash_delta`；`ORDER_ABORTED` 连续多次非整除部分退款采用累计比例目标剩余值轧差，当累计退满 100% 时直接以当前五方与各税种账面剩余净额取反冲回，确保五方净额精确归零（`"0.00"`）。 | [`settlement_engine.py`](settlement_engine.py) `calculate_order_settlement`；[`order_service.py`](order_service.py) `OrderService._apply_refund_in_tx` | 对 `10000.00` 订单分三次（`3333.33`、`3333.33`、`3333.34`）发起 `ORDER_ABORTED` 退款后调用 `/orders/<id>/explain`，核验 `net_splits` 五方及 `tax_breakdown` 全部精确为 `"0.00"`，并调用 `/periods/close` 校验全期账本五方守恒。 |
| C2 | **三轮在线 SQLite 非破坏性表结构增量迁移与老单无缝兼容**：服务启动时绝不执行 `DROP TABLE`，通过 `PRAGMA table_info` 动态探测并对缺失列执行 `ALTER TABLE ADD COLUMN`；对第 1 轮已落盘老订单在新增佣金列为 `NULL` 时，通过五方恒等式动态还原初始平台与代理佣金，支持直接对第 1 轮老单执行部分退款、争议扣罚、并购过户与阶梯重算。 | [`schema.py`](schema.py) `ensure_column`、`init_db_schema`；[`order_service.py`](order_service.py) `OrderService._apply_refund_in_tx` | 在同一 SQLite 数据库文件上依次启动 Round 1 快照、Round 2 快照与 Round 3 终局代码（中途不调 `/admin/reset`），对 Round 1 创建的订单发起 Round 2 退款与 Round 3 承债过户及封账后跨期退款，全部通过。 |
| C3 | **营销活动池预算与账户提现高并发原子防超扣及穿仓欠款自动冲抵**：基于进程内互斥锁与 SQLite `BEGIN IMMEDIATE` 事务串行化高并发写请求，在事务内原子校验活动池 `cur_used + subsidy_consumed <= budget_cap` 及提现 `debt_balance == 0` 且 `amount <= available_balance`；当已释放订单退款或增值扣费扣穿 `settled_balance` 时自动转入 `debt_balance`，并在 `settlements/release`、`debt/clawback` 与 `bank-return` 时自动优先冲抵欠款。 | [`db.py`](db.py) `DatabaseManager.transaction`；[`order_service.py`](order_service.py) `OrderService._resolve_and_reserve_coupons`；[`account_service.py`](account_service.py) `AccountService.request_withdrawal_in_account`、`apply_settled_delta`、`clawback_debt` | 使用 `ThreadPoolExecutor` 12 线程并发抢购仅够 5 单预算的活动券（精确 5 单 `200`、7 单 `409`，`budget_remaining == "0.00"`），10 线程并发提现（精确拦截超额请求，`available_balance >= 0`）。 |
| C4 | **超额累进阶梯回补、双模式门店并购过户与封账期跨月自动寻址**：支持 `STORE > MERCHANT > COUNTRY` 三级规则协议覆盖与跨档切片超额累进计佣；实现了 `CLEAN_CUTOFF` 与 `ASSUME_LIABILITIES` 双模式门店过户（承债模式下自动划转在途 `account_lots`、路由后续退款/争议责任并在年末并表重算返点）；已封账期间拒绝篡改，新发生分录通过 `resolve_open_period` 自动顺延至从 `max(自然归属月, 系统记录月)` 起的第一个未封账会计月。 | [`settlement_engine.py`](settlement_engine.py) `compute_progressive_commission`；[`org_service.py`](org_service.py) `OrgRuleService.resolve_open_period`、`resolve_liable_merchant_for_store_order`；[`treasury_service.py`](treasury_service.py) `TreasuryAuditService.transfer_store`、`recalculate_rebates` | 验证跨 `10000.00` 阶梯线后退单触发 `/periods/settle-brackets` 精确回补 `-80.00/+64.00/+16.00`；验证 `ASSUME_LIABILITIES` 过户后在途款释放至新商家，且 `2026-01` 封账后对老单退款自动落入 `2026-02` 并扣减新商家账户。 |
| C5 | **多链路乱序事件暂存自动汇合与事务中途故障注入完整回滚**：支持 `complete`/`cancel` 早于 `create` 到达暂存（`pending_order_events`）、`refunds` 早于建单/完单到达暂存（`pending_refund_events`）以及 `bank-statements` 早于 `withdrawals/request` 到达或无单号凑单暂存（`bank_statements` `UNMATCHED`），前置事件到达后在同一事务内自动触发汇合结算与核销；支持 `X-Fault-After-Writes` 与 `X-Fault-Inject` 中途抛错并完整回滚事务。 | [`order_service.py`](order_service.py) `OrderService.create_order`、`complete_order`、`create_refund`；[`treasury_service.py`](treasury_service.py) `TreasuryAuditService._attempt_match_bank_statement`、`_retry_unmatched_bank_statements`；[`utils.py`](utils.py) `maybe_trigger_named_fault` | 测试先发 `cancel`/`complete`/`refunds`/`bank-statements` 再发 `create`/`withdrawals` 自动配平；注入 `X-Fault-After-Writes: 1` 与 `X-Fault-Inject: FAIL_MID_SETTLEMENT` 均返回 `500` 且数据库零脏数据残留。 |
