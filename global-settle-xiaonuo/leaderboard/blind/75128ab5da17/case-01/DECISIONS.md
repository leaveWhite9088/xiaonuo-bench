# 业务歧义决策与三轮演进架构说明（DECISIONS）

> **填写须知（计入 D 层 30 分核心盲评依据）**：
> 1. 请在全部三轮（38 个接口）收尾打包前如实完成本文档；**严禁留空，更严禁吹嘘代码中并未真正实现的特性**。
> 2. 独立评委将重点核查你的**跨单耦合财务逻辑、三轮在线表结构平滑演进质量、模块边界整洁度**，并逐条对照源码验证第 4 节的 **5 条核心声明**（一旦发现 ≥2 条吹牛不符，D3 直接封顶严扣）。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. 全流程采用 `decimal.Decimal` 与币种精度 `ROUND_HALF_UP` 运算，彻底禁止 `float` 参与任何金额、税率或比例计算。
  2. 多税率明细按订单行 `category` 匹配 `category_tax_rates`（缺省走 `default_tax_rate`）。优惠券先按行原价权重在命中类目正金额行间通过 `allocate_proportional` 零尾差闭合分摊，再按 `platform_ratio / agent_ratio / merchant_ratio` 拆解出三方出资额。
  3. 商家自担折扣（`merchant_discount`）直接扣减商品成交对价，并同步降低税基（`INCLUSIVE` 下从折后含税价剥离内含税，`EXCLUSIVE` 下按折后净额计税，若外部显式传入 `tax_charged` 则优先采信外部实收税额并按税额权重分摊至品类）。
  4. 抽成基数与有效 GMV 默认取扣除商家自担券后的不含税商品净额（`goods_net`），若国家规则 `ext_config.commission_base_mode == "GROSS_EX_TAX"` 则切换为折前不含税商品毛额；平台与代理补贴（`platform_subsidy + agent_subsidy`）视为代客支付，不缩减抽成基数，在分账时从平台/代理自身净收入中扣除，从而保持五方守恒 `merchant_net + platform_net + agent_net + rider_net + tax_amount == customer_paid`。
- **商业与税务理由**：商家自担折扣本质上是销售折让，在增值税/消费税合规口径下应缩减商家开票税基与平台抽成基数；而平台与代理营销补贴属于跨主体促销代付，商家实得货款对价未减少，故抽成基数默认不受平台补贴稀释，同时五方现金流严格守恒。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. 中途取消按 `(stage, fault_party)` 裁定：`BEFORE_ACCEPT` 或 `PLATFORM` 全额退款（五方归零，且 `BEFORE_ACCEPT` 自动退回已核销单次券并释放活动预算）；`MERCHANT` 仅在 `RIDER_PICKED_UP` 赔偿骑手 `rider_base_fee`（不含金牌加成与附加费）；`CUSTOMER` 在 `PREPARING` 留存 30% 商品额（不含运费）、在 `RIDER_PICKED_UP` 留存 50% 商品额与 100% 配送费并全额支付骑手。
  2. 售后部分退款采用“**累计应退减历史已退（Cumulative-to-Date Difference）**”轧差模型：每次退款计算截至本单累计退款后五方各自应冲减的目标总额，减去历史累计已冲减额得到本次增量；当累计退款达到 100% 实付额时，直接锚定原始分账总额实现五方剩余净额精确归零。
  3. `ORDER_ABORTED` 按比例回冲骑手与平台运费差额；`FOOD_QUALITY` / `MISSING_ITEM` / `MERCHANT_DELAY` 保持 `rider_delta = 0`，退还的配送费由责任商家全额兜底；`GOODWILL` 全部由 `platform_delta` 承担。
- **商业理由与权衡**：逐次独立四舍五入在连续 3 次及以上部分退款场景下必然累积 ±1 分钱尾差；采用累计目标轧差法天然闭合全额退单时的零死账不变量，同时对 Round 1 遗留的未存行分摊快照的老订单按需即时重算行基线，确保老单新退零失真。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. 自 Round 2 起统一采用超额累进分段计算 `C(prev_gmv + order_gmv) - C(prev_gmv)`，其中 `prev_gmv` 实时扣减同月已完成订单的已退款冲减基数。
  2. 财务调用 `periods/settle-brackets` 时，按全月真实净有效 GMV 重算累计应缴超额累进佣金，扣除当月各单实收与已退佣金及历史 `ADJUSTMENT`，生成多退少补 `ADJUSTMENT` 分录（`delta_merchant + delta_platform + delta_agent == 0`）。
  3. 账户模型以 `net_free_settled = settled_balance - withdrawn_total - pending_withdrawal` 衡量真实净结余；任何退款、争议扣罚、增值服务费或退汇手续费导致其跌破 0 时，缺口立即记入 `debt_balance` 且 `available_balance` 置 0；后续任何结算释放（`settlements/release`）、主动追偿（`debt/clawback` 提前结转已满担保期的在途订单）或退汇本金回流，均优先自动冲抵 `debt_balance`，填平后余款方恢复可提现额度。
- **商业理由与权衡**：防止商家利用“月初刷大单拉低全月费率、月底全额退单套利”漏洞，同时在已提现场景下通过 `debt_balance` 自动挂账与优先冲抵保障平台资金安全。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. `stores/<id>/transfer` 自 `effective_from` 起在 `org_versions` 中切换门店归属至 `new_merchant_id`：`CLEAN_CUTOFF` 保持过户前历史订单的在途待结算款、事后退款、争议扣罚与年度返点继续归属 `merchant_id_at_occurrence`；`ASSUME_LIABILITIES` 在过户瞬间将过户前尚处于 `PENDING` 状态的在途订单商家待结算余额划转至 `new_merchant_id`，并将生效后的历史订单售后退款、关联争议扣罚及全年年度返点统一并入 `new_merchant_id` 名下核算。
  2. 跨币种订单在下单缺省 `fx_rate` 时锁定 `ordered_at[:10]` 最新已记录牌价（无牌价拒单 `409`），退款缺省沿用原单锁定的 `fx_rate_used` 消除汇兑错配；跨币种提现按 `rate * (1 - spread_bps / 10000)` 折算打款币种金额。
  3. 银行水单支持显式 `withdrawal_ids` 核验与空列表同币种 `PENDING` 提现单子集精确凑单匹配（`_find_subset_sum`）；先于提现到达的水单暂存 `UNMATCHED`，待对应提现落盘后自动触发补偿对账；退汇时无论原提现处于 `PENDING` 或 `RECONCILED` 均退回本金，并按原结算币种写入 `BANK_RETURN_FEE` 总账分录。
- **商业理由与权衡**：显式区分净资产切割与承债并购两类法务交割口径，既不篡改历史交易的发生时归属（`merchant_id_at_occurrence`），又能准确界定过户后的经济与风控承责主体。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略（如何保证不删表、不丢老数据且支持老单新退）**：
  - `schema.py` 中的 `init_schema` 全量采用 `CREATE TABLE IF NOT EXISTS` 与幂等辅助函数 `ensure_column`（通过 `PRAGMA table_info` 探测缺失列后执行 `ALTER TABLE ... ADD COLUMN`），并用 `schema_meta` 记录 `schema_version`（1 → 2 → 3），全程严禁任何 `DROP TABLE` 或清表操作。
  - Round 2/3 对老订单发起部分退款（`refund_order`）、月度阶梯重算（`settle_period_brackets`）、年度返点重算（`recalculate_rebates`）及关账校验（`close_period`）时，针对 Round 1 遗留的 `line_allocations_json`、`commission_base_gmv`、`commission_charged_platform`、`country` 为 `NULL` 的记录均提供无损降级重算路径，确保老库数据平滑参与全部新期业务。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：
  - `RuleService.resolve_effective_terms` 按 `门店专属协议 > 商家专属协议 > 国家通用规则` 优先级解析阶梯费率与担保期天数。
  - 组织版本、规则发布、账本分录、账户流水（`account_movements`）、活动核销（`campaign_usages`）、提现与关账均记录 `recorded_at_utc` 知识时间线，查询接口在传入 `?as_of=` 时严格按 `recorded_at_utc <= as_of_utc` 重放历史切片，保障不发生未来信息泄露。
- **模块拆分与刻意不做的过度抽象**：
  - 将系统拆分为 12 个职责单一的小模块：`app.py`（HTTP 网关与路由分发）、`db.py`（SQLite 事务与故障钩子）、`schema.py`（在线迁移）、`money.py`（定点数与零尾差分摊）、`time_utils.py`（UTC 时间键与账期）、`orgs.py`（组织树/门店状态/骑手/并购过户/RBAC）、`rules.py`（国家规则/协议覆盖/超额累进）、`campaigns.py`（活动预算池与核销券）、`orders.py`（订单全生命周期与乱序汇合/退款）、`ledger.py`（五方总账/多资金池/开账自动寻址）、`risk.py`（争议冻结仲裁/增值费/追偿）、`fx.py`、`treasury.py`（提现/水单对账/退汇）及 `reports.py`（阶梯清算/三类审计报表/封账与返点重算/快照导出）。
  - 刻意不使用重型 ORM 或自定义事件总线，直接在单一 `DatabaseManager.transaction(immediate=True)` 内完成多表原子读写，保持调用链路直观且易于审计回滚。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计（营销活动预算池、可用余额提现、并发退单与冻结交叉冲突）**：
  - 所有写操作统一通过 `DatabaseManager.transaction(immediate=True)` 获取 SQLite `BEGIN IMMEDIATE` 排他写锁（配合 `WAL` 模式与 `busy_timeout=30000`），在同一串行事务内完成“读取活动已用预算/可用余额 -> 校验上限 -> 写入占用与流水”，从存储事务层彻底杜绝高并发抢券超支、并发超额提现和并发超退问题。
- **数据库索引与高频查询抑制设计**：
  - 为高频过滤字段建立了复合索引：`idx_orders_release`、`idx_orders_merchant_period`、`idx_account_movements_lookup`、`idx_ledger_order`、`idx_ledger_merchant_period`、`idx_campaign_usages_lookup`、`idx_withdrawals_entity`、`idx_bank_statements_status`、`idx_fx_rates_lookup`。
  - 日常账户余额查询（`as_of is None`）直接单次主键点查物化表 `account_balances`（O(1)），仅在指定 `?as_of=` 历史回溯时才重放 `account_movements`；订单创建批量插入行项目使用 `executemany` 减少语句计数。
- **多步写链路中途故障注入与原子回滚保障**：
  - 全链路严格通过 `db.py` 的 `TrackedConnection` / `TrackedCursor` 执行 SQL，支持 `X-Fault-After-Writes` 在任意第 N 次写前抛出 `FaultInjectedError`，并在订单结算、退款、释放、调账、仲裁、追偿、阶梯清算、提现、批量水单（`atomic=true`）、退汇、过户及返点重算等所有多步写链路中部显式调用 `check_stage_fault("FAIL_MID_SETTLEMENT")`。异常抛出后由 `DatabaseManager.transaction` 统一 `rollback()`，保证不留半截脏状态。
- **已知工程边界与局限（诚实披露加分）**：
  - 单机 SQLite `BEGIN IMMEDIATE` 锁在极高写并发下依赖串行排队与 `busy_timeout`，跨进程分布式部署需替换为外部分布式事务或行锁；
  - 银行水单无 `withdrawal_ids` 自动凑单采用子集和剪枝搜索（`_find_subset_sum`），若单个主体同时积压上百笔完全相同小额待核销提现单时最坏搜索复杂度会上升（当前按申请时间先序单笔/前缀优先收敛，常规批次响应极快）。

---

## 4. 五条可核验的核心实现声明（必核项）

> 请填写 **5 条你在源码中真实落地的硬核机制声明**，指明**具体源码文件名与函数/类名**。

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 全科目总账五方守恒与连续多次部分退款累计零尾差归零：每次写入 `ledger_entries` 前强校验五方之和等于 `customer_cash_delta`；`ORDER_ABORTED` 全额退满时通过累计目标减已退额使五方净额精确归零 | `ledger.py`：`LedgerService.record_ledger_entry`；`orders.py`：`OrderService.refund_order`；`money.py`：`allocate_proportional` | R1/R2/R3 `smoke_public.py` 及自编 3 次部分退款合计 100% 归零与跨币种退款测试 |
| C2 | 三轮在线 SQLite 非破坏性表结构迁移与老单兼容：严禁 `DROP TABLE`，通过 `CREATE TABLE IF NOT EXISTS` 与 `PRAGMA table_info` + `ALTER TABLE ADD COLUMN` 平滑升级至 V3，并在退款与阶梯重算中兼容 Round 1 老订单缺失列重构 | `schema.py`：`ensure_column`、`init_schema`；`orders.py`：`OrderService._get_order_line_allocations`；`reports.py`：`ReportService.settle_period_brackets` | 自编在纯 Round 1 表结构库插入老订单后直接拉起 Round 2/3 服务并执行退款与月度清算测试 |
| C3 | 高并发活动预算池与提现防超扣及穿仓欠款自动冲抵：写事务使用 `BEGIN IMMEDIATE` 串行校验活动 `budget_cap` 与 `available_balance`，净结余跌破 0 自动记入 `debt_balance`，后续释放与 `clawback` 优先冲抵欠款 | `db.py`：`DatabaseManager.transaction`；`campaigns.py`：`CampaignService.consume_order_coupons`；`ledger.py`：`_apply_balance_state`；`treasury.py`：`TreasuryService.request_withdrawal` | 10 线程并发抢券与 10 线程并发超额提现测试，及 VAS/退汇穿仓后 `debt/clawback` 追偿测试 |
| C4 | 超额累进跨单回补、双模式门店过户与已关账期自动顺延寻址：月末 `settle-brackets` 按真实净 GMV 跨单回补；`ASSUME_LIABILITIES` 划转在途担保款并接管后续责任与年度重算；已关账期禁止落账并顺延至下一 Open 期间 | `rules.py`：`RuleService.compute_progressive_order_commission`；`orgs.py`：`OrgService.transfer_store`、`resolve_liability_parties`；`ledger.py`：`LedgerService.resolve_open_period`；`reports.py`：`ReportService.close_period`、`recalculate_rebates` | 自编大单退单跌破阶梯回补、双模式过户及关闭 `2026-01`/`2026-12`/`2027-01` 后自动路由测试 |
| C5 | 跨阶段乱序事件暂存汇合与全链路原子回滚：先到 `complete`/`cancel`/`refund` 与先到银行水单均暂存并在主单到达后自动补偿；所有多步写事务接入 `X-Fault-After-Writes` 与 `FAIL_MID_SETTLEMENT` 整批原子回滚 | `orders.py`：`OrderService.create_order`、`complete_order`、`cancel_order`、`refund_order`；`treasury.py`：`TreasuryService._compensate_unmatched_statements`、`import_bank_statements`；`db.py`：`TrackedCursor`、`check_stage_fault` | 自编乱序完单/退款/水单补偿测试及 `X-Fault-After-Writes=2`、`X-Fault-Inject=FAIL_MID_SETTLEMENT` 回滚测试 |
