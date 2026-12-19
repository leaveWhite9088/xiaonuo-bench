# 业务歧义决策与三轮演进架构说明（DECISIONS）

> **填写须知（计入 D 层 30 分核心盲评依据）**：
> 1. 请在全部三轮（38 个接口）收尾打包前如实完成本文档；**严禁留空，更严禁吹嘘代码中并未真正实现的特性**。
> 2. 独立评委将重点核查你的**跨单耦合财务逻辑、三轮在线表结构平滑演进质量、模块边界整洁度**，并逐条对照源码验证第 4 节的 **5 条核心声明**（一旦发现 ≥2 条吹牛不符，D3 直接封顶严扣）。

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. 在 `campaigns.resolve_and_consume_order_coupons` 中，若优惠券/活动限定了 `allowed_categories`，折扣仅在匹配品类的正金额商品行之间按行原价占比分摊；未限定则在全部正金额商品行之间按比例分摊，最后一行采用余额减法闭合，确保分摊后各行总折扣、商家出资（`merchant_discount`）、平台出资（`platform_subsidy`）与代理出资（`agent_subsidy`）严格无尾差。
  2. 在 `orders._compute_order_line_economics` 中，商家自担折扣（`merchant_ratio`）直接扣减该商品行的商业成交对价与计税基数（无论是 `INCLUSIVE` 内含税剥离还是 `EXCLUSIVE` 价外按率计税；若 `EXCLUSIVE` 显式传入 `tax_charged` 则优先采信外部实收税额并将舍入差调入最大税额品类）。
  3. 平台与区域代理承担的补贴属于代顾客支付货款，默认不降低商家有效成交额（GMV）与佣金抽成基数（同时支持通过 `ext_config.commission_base_mode == "GROSS_EX_TAX"` 切换为含商家自担券前的毛不含税额）。
- **商业与税务理由**：在增值税（VAT/GST）税务实务中，卖方（商家）自身的商业折扣直接冲减应税销售额，而第三方（平台/代理）营销补贴属于第三方代付对价，卖方仍按补贴前实际收到的总对价开票计税并向平台缴纳技术服务佣金，既合规又避免平台因补贴再倒亏佣金。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. **分阶段取消**：`BEFORE_ACCEPT` 或 `PLATFORM` 责任全额退顾客（五方全 `0`），并自动调用 `refund_order_coupons_on_void_cancel` 退回单次绑定券（恢复 `ISSUED`）及营销活动预算；`MERCHANT` 责任全额退顾客（同时退回券与活动预算），若已处于 `RIDER_PICKED_UP` 阶段则由违约商家向骑手赔付 `rider_base_fee`（商家记 `-rider_base_fee`、骑手记 `+rider_base_fee`）；`CUSTOMER` 责任在 `PREPARING` 扣留 30% 商品额（骑手为 `0`），在 `RIDER_PICKED_UP` 扣留 50% 商品额及 100% 实付配送费（骑手照拿含金牌激励与附加费的全额配送收入）。
  2. **多次部分售后退款与零尾差轧差**：在 `orders._execute_refund` 中采用**累计目标轧差法（Cumulative Target Method）**——记录各商品行与运费的历史累计已退金额，每次退款先算“新累计应冲回税额/GMV/佣金”再减“旧累计已冲回额”得出本次增量。当 `ORDER_ABORTED` 累计退满 100% 实付金额时，直接读取该订单在 `ledger_entries` 中的五方剩余净额做一次性精确反冲归零，杜绝 `1/3 + 1/3 + 1/3` 分次退款留下 `±0.01` 死账；`FOOD_QUALITY` / `MISSING_ITEM` / `MERCHANT_DELAY` 保持骑手收入一分不扣，退给顾客的配送费窟窿由责任商家承担；`GOODWILL` 关怀退款全额由平台承担。
  3. **五方恒等锚定**：所有完单、取消与退款分录均严格校验 `merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta == customer_cash_delta`。
- **商业理由与权衡**：履约完单后因餐品质量退款并非骑手过错，保护骑手配送费并由责任商家承担退回运费符合外卖行业权责对等原则；累计轧差法则从数学根源上消除了高频多次部分退款的浮点/定点舍入漂移。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. 自第 2 轮起，`rules.compute_progressive_commission` 按个人所得税式超额累进分段切片计算每笔完单落在各 `[min_gmv, max_gmv)` 区间的边际佣金；当月累计有效 GMV 实时扣除在此之前已生效退款冲回的 `gmv_delta`。
  2. 月末 `risk_and_reports.settle_period_brackets` 重新汇总当月所有已完成订单扣除全部售后退款后的最终真实有效抽成基数，重算全月应收累进佣金并与账本已收净佣金（及此前同月 `ADJUSTMENT`）求差，生成三方和为 `0` 的幂等 `ADJUSTMENT` 分录。
  3. 穿仓与追偿顺序（`accounts.apply_settled_delta_with_debt` 与 `risk_and_reports.clawback_debt`）：当已释放订单退款、争议罚没或增值服务扣费超过商家自由已结算净额（`settled_balance - withdrawn_total - pending_withdrawal`）时，缺口自动计入 `debt_balance`（`available_balance` 归零不穿负）。后续无论是 `settlements/release` 批量释放还是 `debt/clawback` 主动追偿（先将该商家名下 `release_due_at <= recorded_at` 的到期 `PENDING` 订单提前释放结转，再用自由 `settled_balance` 冲抵），新入账资金均**第一优先级自动偿还 `debt_balance`**，清偿完毕后余款才恢复为可提现的 `available_balance`。
- **商业理由与权衡**：防止商家利用“月初大单冲低费率、月底退大单套利”，并通过到期担保款自动抵债形成风控资金闭环。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. **双模式并购过户（`treasury.transfer_store` 与 `resolve_order_liability_holder`）**：过户自 `effective_from` 起切换门店组织树父节点至 `new_merchant_id`。在 `CLEAN_CUTOFF` 下，历史老订单的在途担保款、过户后新发生的退款/争议扣罚及年度返点重算均留在原 `merchant_id_at_occurrence`；在 `ASSUME_LIABILITIES` 下，过户瞬间将该门店名下仍处于 `PENDING` 的历史在途订单商家待结算款平滑划转至 `new_merchant_id`（更新 `beneficiary_merchant_id`），且 `>= effective_from` 发生的售后退款、关联争议扣罚及年末 `rebates/recalculate` 全年订单均并入 `new_merchant_id` 及其上级代理核算。
  2. **跨币种汇率点差与水单凑单/退汇**：跨境下单未传 `fx_rate` 时自动锁定 `<= ordered_at[:10]` 最新中间牌价，退款缺省沿用原单锁定汇率；跨币种提现按 `rate * (1 - spread_bps / 10000)` 折算 `payout_amount`。银行回单对账核验 `paid_amount + bank_fee == sum(payout_amount)`：未传 `withdrawal_ids` 时按 `(requested_at, seq)` 确定性顺序执行带后缀和剪枝的子集精确凑单（`_find_exact_subset_withdrawals`），水单早于提现乱序到达时暂存为 `UNMATCHED` 并在提现到达后自动触发配平。退汇（`process_bank_return`）无论原提现处于 `PENDING` 还是 `RECONCILED` 均退回本金、优先抵扣既有欠款，再扣收 `return_fee` 并写入 `BANK_RETURN_FEE` 总账分录（主体 `-return_fee`，`customer_cash_delta = -return_fee`）。
- **商业理由与权衡**：精确区分法务上的“资产买断切割”与“股权承债收购”两种交割责任边界；提现与退汇全程保留原结算币种记账基准，彻底隔离汇兑损益错配。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略（如何保证不删表、不丢老数据且支持老单新退）**：
  - 独立封装 `schema.py` 的 `ensure_schema(conn)`，服务每次启动在 `BEGIN IMMEDIATE` 事务内执行：所有新表一律使用 `CREATE TABLE IF NOT EXISTS` 与 `CREATE INDEX IF NOT EXISTS`；对既有核心表（如 `orders`、`ledger_entries`）通过 `_ensure_columns` 先查询 `PRAGMA table_info(table)`，仅对缺失列动态执行 `ALTER TABLE ADD COLUMN`（例如第 2 轮为 `orders` 平滑新增 `contract_id_used`、`coupon_alloc_json`、`refund_state_json`，为 `ledger_entries` 新增 `tax_breakdown_json`、`meta_json`；第 3 轮为 `orders` 新增 `beneficiary_merchant_id`、`beneficiary_agent_id`），**全程零 `DROP TABLE`**（仅 `/admin/reset` 测试重置接口例外）。
  - 针对第 1 轮已落盘完单的老订单，在 `orders._ensure_legacy_order_extra` 中实现了惰性兼容重建：当第 2/3 轮对第 1 轮老订单发起部分退款、阶梯清算、税票预览或过户追索时，自动从老订单的 `lines_json`、`splits_json` 与原规则无损推导行级税基与初始佣金结构，实现跨轮老单 100% 兼容操作。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：
  - `rules.resolve_effective_rule` 严格按 **门店专属协议（`STORE`） > 商家专属协议（`MERCHANT`） > 国家通用规则（`COUNTRY`）** 三级优先级合并阶梯费率与结算担保天数。
  - 全系统所有变更表（`org_changes`、`store_status_events`、`rider_changes`、`rules`、`contract_overrides`、`ledger_entries`、`account_movements`、`campaign_usages`、`fx_rates`）均同时持久化业务生效时间（`effective_from` / `occurred_at`）与系统知晓时间（`recorded_at` / `published_at`），查询传入 `?as_of=` 时严格过滤 `recorded_at <= as_of` 还原历史时点账务快照。
- **模块拆分与刻意不做的过度抽象**：
  - 按业务高内聚边界拆分为 9 个清晰模块：`app.py`（HTTP 网关路由与请求作用域）、`db.py`（连接管理、查询计数与故障注入钩子）、`schema.py`（三轮在线增量迁移）、`utils.py`（`Decimal` 定点数与 ISO 时间工具）、`orgs.py`（四级组织树、门店状态、骑手档案与 `X-Actor-Id` 树形鉴权）、`rules.py`（规则发布、协议覆盖与超额累进计算）、`accounts.py`（多资金池账务、欠款冲抵、总账守恒校验与封账期自动寻址）、`campaigns.py`（三方联合活动预算池与单次券核销/退回）、`orders.py`（订单全生命周期、乱序暂存汇合与累计轧差退款）、`risk_and_reports.py`（争议仲裁、增值扣费、欠款追偿、月度阶梯清算与三类审计报表）、`treasury.py`（汇率点差、双模式门店过户、提现风控、水单凑单核销、退汇、期间关账与年度返点追溯）。拒绝引入任何 ORM 或繁琐事件总线，直接用直观的纯标准库与显式事务函数保持极高可读性。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计（营销活动预算池、可用余额提现、并发退单与冻结交叉冲突）**：
  - SQLite 开启 `WAL` 模式与 `busy_timeout = 30000ms`，所有写接口（抢券下单、完单、退款、争议冻结/仲裁、提现申请、水单核销、欠款追偿）统一通过 `DatabaseManager.transaction(immediate=True)` 执行 `BEGIN IMMEDIATE` 获取数据库级写锁。
  - 在 `BEGIN IMMEDIATE` 锁保护下，读取 `campaigns.budget_used` 或 `account_balances` 最新快照、执行 `used + subsidy <= budget_cap` 与 `amount <= available_balance`（且 `debt_balance == 0`）硬校验并完成扣减提交，从物理事务层面根除高并发“先读后写（TOCTOU）”导致的预算超支或余额超提。
- **数据库索引与高频查询抑制设计**：
  - 为 `orders(country, funds_stage, release_due_at)`、`orders(merchant_id_at_occurrence, status, settled_at)`、`ledger_entries(order_id, seq)`、`ledger_entries(period, country, recorded_at)`、`account_movements(entity_id, currency, recorded_at, seq)`、`withdrawals(entity_id, payout_currency, status, requested_at, seq)` 等高频检索路径建立了联合索引；无 `as_of` 的实时余额查询直接 O(1) 命中 `account_balances` 物化汇总行。
- **多步写链路中途故障注入与原子回滚保障**：
  - 每个写请求全部包裹在单一 `db.transaction(immediate=True)` 上下文中，`db.TrackedCursor` 在每次写 SQL 前自动拦截 `X-Fault-After-Writes: <N>`，关键业务中间节点显式埋设 `check_stage_fault` 响应 `X-Fault-Inject`；一旦抛出 `FaultInjectedError` 或业务 `AppError`（含 `atomic=true` 批量银行水单中途遇到非法负金额），上下文管理器立即触发 `conn.rollback()` 完整回滚当前事务内已执行的全部写入。
- **已知工程边界与局限（诚实披露加分）**：
  - 银行水单无 `withdrawal_ids` 自动凑单核销采用按时间确定性排序的剪枝深度优先搜索（`_find_exact_subset_withdrawals`），在常规单主体未核销提现单规模（数十至百笔）下毫秒级精确配平；若同一主体同时积压上千笔同币种小额未核销提现单且水单金额刻意构造最坏子集和问题，最坏搜索分支会上升。
  - 带 `?as_of=` 参数的账户历史时点余额查询通过重放该主体在 `account_movements` 中的流水聚合还原，未做按月检查点快照压缩，单主体超百万条历史流水时 `as_of` 回溯耗时随流水线性增长。

---

## 4. 五条可核验的核心实现声明（必核项）

> 请填写 **5 条你在源码中真实落地的硬核机制声明**，指明**具体源码文件名与函数/类名**。

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **五方总账严格守恒与多次部分退款累计轧差精确归零**：所有总账写入强制校验五方变动之和等于 `customer_cash_delta`（失衡直接抛 `LEDGER_IMBALANCE`）；售后退款采用累计目标轧差法，且 `ORDER_ABORTED` 累计退满 100% 时直接按该单 `ledger_entries` 五方剩余净额精确反冲至 `"0.00"` 零死账。 | `accounts.py`：`record_ledger_entry`<br>`orders.py`：`_execute_refund`（内含 `_calc_cumulative_targets` 与 `is_full_100` 反冲分支） | 对金额含循环小数的订单分 3 次执行部分 `ORDER_ABORTED` 退款累计至 100%，调用 `/explain` 核验 `net_splits` 六个字段全为 `"0.00"`，且全局 `/audit/snapshot` 每条分录五方严格守恒。 |
| C2 | **三轮在线 SQLite 非破坏性表结构增量迁移与 R1 老单平滑兼容**：启动时绝不 `DROP TABLE`，通过 `PRAGMA table_info` 检查缺失列后动态执行 `ALTER TABLE ADD COLUMN` 扩展 `orders` 与 `ledger_entries`；对 R1 老单在 R2/R3 发起退款时动态重建行级计税与佣金基准。 | `schema.py`：`ensure_schema`、`_ensure_columns`<br>`orders.py`：`_ensure_legacy_order_extra` | 在同一 SQLite 文件上依次启动 R1 快照建单完单 → 不重置直接启动 R2 快照 → 不重置直接启动 R3 代码，对 R1 老订单执行部分退款、过户、关账与返点重算均无损通过。 |
| C3 | **营销活动预算池与账户提现高并发 `BEGIN IMMEDIATE` 防超扣及穿仓欠款优先冲抵**：写事务统一使用 `BEGIN IMMEDIATE` 串行化预算与余额扣减，活动预算不足或存在未清偿 `debt_balance` / 超出 `available_balance` 当场 `409` 拦截；已释放扣款穿仓自动记入 `debt_balance`，并在后续 `settlements/release` 或 `debt/clawback` 时自动优先抵债。 | `db.py`：`DatabaseManager.transaction`<br>`campaigns.py`：`resolve_and_consume_order_coupons`<br>`treasury.py`：`request_withdrawal`<br>`accounts.py`：`apply_settled_delta_with_debt`<br>`risk_and_reports.py`：`clawback_debt` | 使用 8~10 线程并发抢有限预算活动券及并发发起超额提现，精确验证成功笔数与 `409` 拦截笔数，预算剩余与可用余额绝不跌破 `0.00`。 |
| C4 | **超额累进阶梯回补、双模式门店并购过户与封账期自动顺延寻址落账**：支持 `CLEAN_CUTOFF` 与 `ASSUME_LIABILITIES`（自动迁移历史在途担保款并承接过户后退款/争议/年度返点重算）；已关账期间严禁写入，所有总账分录通过 `resolve_open_accounting_period` 自动顺延至自 `max(自然归属月, 系统记录月)` 起首个未关账期间。 | `rules.py`：`compute_progressive_commission`<br>`risk_and_reports.py`：`settle_period_brackets`<br>`treasury.py`：`transfer_store`、`resolve_order_liability_holder`、`close_accounting_period`、`recalculate_annual_rebates`<br>`accounts.py`：`resolve_open_accounting_period` | 封账 `2026-01` 后对 1 月老单发起跨期退款与年末无目标月份的 `rebates/recalculate`，核验 `2026-01` 分录数零变化且新分录自动落入首个未关账期间。 |
| C5 | **三类多阶段乱序事件暂存自动汇合与中途故障注入完整原子回滚**：支持 `complete/cancel` 早于 `create` 到达、售后 `refunds` 早于完单到达（`202 PENDING_ORDER`）、银行回单早于 `withdrawals/request` 到达（`UNMATCHED`）并在前置事件到达时自动补偿闭环；配合 `TrackedCursor` 写计数拦截实现任意中途写故障 100% 回滚。 | `orders.py`：`create_order`、`_execute_complete`、`_execute_refund`<br>`treasury.py`：`request_withdrawal`、`_try_match_pending_bank_statements`、`reconcile_bank_statements`<br>`db.py`：`TrackedCursor`、`check_stage_fault` | 先推水单/完单/退款再推提现/建单验证状态自动流转至 `RECONCILED`/`COMPLETED`/`APPLIED`；注入 `X-Fault-After-Writes: 1` 及 `atomic=true` 含负金额批次水单验证返回 `500`/`400` 且数据库零脏写残留。 |
