# 业务歧义决策与三轮演进架构说明（DECISIONS）

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  - 全链路严格使用 Python `Decimal`（HTTP 入口 `money.json_loads` 以 `parse_float=Decimal` 解析，避免二进制浮点混入），金额按币种 `currency_decimals` 执行 `ROUND_HALF_UP` 舍入（如 `EUR`/`SGD` 2 位，`JPY`/`KRW`/`VND` 0 位）。
  - 混合税率商品按行归类计算（缺失品类回退 `default_tax_rate`）：`INCLUSIVE` 模式按 `l_net = q(l_gross / (1 + rate))`、`l_tax = l_gross - l_net` 剥离内含税，确保行内净额与税额之和严格闭合；`EXCLUSIVE` 模式按行计税，若订单显式传入 `tax_charged`，则优先采信外部实收税额并用最大余数法（`money.allocate_proportional`）分摊至品类明细。
  - 三方联合补贴券（`platform_ratio + agent_ratio + merchant_ratio == 1`）先按 `platform_sub = q(d * p_ratio)`、`agent_sub = q(d * a_ratio)`、`merchant_disc = d - platform_sub - agent_sub` 拆分以消除尾差。商家自担折扣按 `allowed_categories` 在正金额商品行剩余可折余额间按占比分摊（未限定则在全部正金额行间分摊），直接冲减商品计税基数；平台与代理补贴视作代顾客支付，不降低商品含税/不含税对价。
  - 佣金与 GMV 基数默认取扣除商家自担折扣后的不含税商品净额；若规则 `ext_config.commission_base_mode == "GROSS_EX_TAX"`，则切换为折前原不含税商品净额。
- **商业与税务理由**：商家自担折扣属于销售折让，在增值税实务中直接调减计税营业额；平台/代理补贴属于第三方营销对价，不应压缩税基或导致商家多扣/少扣补贴。采用最大余数法可保证多行分摊严格闭合到分/日元，避免出现“分摊之和 ≠ 券面额”。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  - 取消结算：`BEFORE_ACCEPT` 或 `fault_party == "PLATFORM"` 全额退款（五方变动全 `0`），其中 `BEFORE_ACCEPT` 自动退回已使用预绑定券并归还活动预算与订单计数；`MERCHANT` 责任仅在 `RIDER_PICKED_UP` 阶段向商家扣除 `rider_base_fee`（不含金牌激励与附加费）赔付骑手；`CUSTOMER` 责任在 `PREPARING` 留存商品 `30%`（运费全退、骑手得 `0`），在 `RIDER_PICKED_UP` 留存商品 `50%` 及 `100%` 实付配送费（骑手照拿全额配送收入含金牌激励）。
  - 多次部分售后退款：采用**累计目标轧差法**计算本次各科目变动。`ORDER_ABORTED` 同步按商品与运费累计退还比例冲回五方（且当累计退满 `customer_paid` 时，直接按 `-(原分账额 - 累计已冲回额)` 结转，数学上确保五方剩余净额精确归零）；`FOOD_QUALITY` / `MISSING_ITEM` / `MERCHANT_DELAY` 保持骑手 `rider_delta = 0`，若同时退还运费则由责任商家以兜底轧差承担该差额；`GOODWILL` 100% 由平台承担，不调减商家收入、税额及佣金基数。若传有 `line_refunds` 且有行级快照，在非全退且未覆盖 `refund_tax_amount` 时按对应明细行税率计算品类税额冲减。
  - 若订单仍在 `PENDING` 池，退款与追加骑手补贴均写入 `funds_stage = 'PENDING'` 的总账分录，`settlements/release` 释放时按该单全部 `PENDING` 分录净额聚合结转；若订单已释放，则直接作用于 `settled_balance` 并触发欠款归一化。
- **商业理由与权衡**：传统逐笔按比例四舍五入在多次部分退款后极易残留 `±0.01` 死账。累计目标轧差法在保持每单每笔分录五方严格守恒的同时，彻底杜绝了多笔小额退款后的尾差残留。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  - 专属协议优先级固定为 **门店协议 > 商家协议 > 国家通用规则**，阶梯抽成统一采用超额累进分段计算（`settlement_calc.compute_marginal_commission`），按 `[min_gmv, max_gmv)` 区间切片累加。
  - `periods/settle-brackets` 按商家/币种/命中阶梯签名重新核算该月最终有效净成交额（扣减 `refunded_commission_base`）的应缴超额累进佣金，与 `COALESCE(source_period, period) == period` 下已记账的 `SETTLEMENT`、`REFUND`、`ADJUSTMENT` 净佣金求差，生成三方零和 `ADJUSTMENT` 分录（商家 = `-(Δ平台 + Δ代理)`）。引入 `source_period` 列保证即便自然月已封账且调整分录顺延落入次月，后续重跑清算也不会漏算或重复回补。
  - 穿仓欠款归一化不变量（`ledger_service.normalize_entity_debt`）：定义 `free_settled = settled_balance - withdrawn_total - pending_withdrawal`。任一扣款导致 `free_settled < 0` 时，缺口等额上移 `settled_balance` 并记入 `debt_balance`；后续任一结算释放或本金退回导致 `free_settled > 0` 且 `debt_balance > 0` 时，优先自动用 `min(free_settled, debt_balance)` 冲抵欠款，使 `debt_balance * free_settled == 0` 恒成立，且 `available_balance = max(0, settled_balance - frozen_balance - withdrawn_total - pending_withdrawal)`。`debt/clawback` 会先执行归一化，再将名下已满担保期的 `PENDING` 订单提前释放并冲抵欠款。
- **商业理由与权衡**：`debt_balance` 与 `free_settled` 互斥可同时满足“不可提现穿仓”“新入账先还债后解冻”以及“账户净权益 = `settled - withdrawn - pending_withdrawal - debt` 严格对齐总账代数和”。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  - 过户生效时同步写入 `store_transfers` 与新的 `org_versions` 版本，因此组织树查询、新订单及 `CURRENT` 归属报表立即切换至新商家。
  - `CLEAN_CUTOFF` 仅切割未来新订单，历史老订单的待释放担保款、后续退款、关联争议扣罚与年度返点均留归原发生商家及其代理；`ASSUME_LIABILITIES` 在过户事务内直接将过户前已下达但仍为 `PENDING` 的老订单担保款从原商家/代理 `pending_balance` 划转至新商家/新代理并更新 `pending_owner_merchant_id` / `pending_owner_agent_id`，同时过户生效后新发生的售后退款、关联争议罚没以及年度返点重算通过 `resolve_effective_order_owner` 沿过户链归集给承债新商家（遇 `CLEAN_CUTOFF` 节点终止传导）。
  - 跨币种订单结算若未显式传入 `fx_rate`，在创单事务中锁定 `ordered_at[:10]` 最新中间牌价（无点差；缺失牌价返回 `409`），后续退款未传 `fx_rate` 时沿用原单锁价。跨币种提现则按 `requested_at[:10]` 最新牌价扣减点差 `effective_rate = rate * (1 - spread_bps / 10000)` 折算打款币种金额。
  - 银行水单对账以 `paid_amount + bank_fee` 对齐 `payout_amount` 之和：指定 `withdrawal_ids` 若存在未到达提现单则暂存 `UNMATCHED` 并在后续提现到达时自动重配；未指定单号时在整数最小货币单位空间执行动态规划子集凑单（`_find_subset_sum_ids`）。退汇冲正时，从 `PENDING` 退回扣减 `pending_withdrawal`，从 `RECONCILED` 退回扣减 `withdrawn_total`（不重复累加 `settled_balance`），退汇费单独写入 `BANK_RETURN_FEE` 五方守恒总账分录（主体与 `customer_cash_delta` 均记 `-return_fee`）。
- **商业理由与权衡**：不在退汇时重复增加 `settled_balance`，避免与“从 `withdrawn_total` 冲减”叠加造成双倍退本金；子集凑单使用整数最小单位 DP，兼顾精确性与无浮点误差。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：
  - `schema.py` 的 `ensure_schema` 在 `BEGIN IMMEDIATE` 单事务中执行全量 `CREATE TABLE IF NOT EXISTS`、`ensure_column`（先查 `PRAGMA table_info` 再按需 `ALTER TABLE ... ADD COLUMN`）与 `CREATE INDEX IF NOT EXISTS`，绝不 `DROP TABLE` 清空已有数据。
  - 通过 `schema_meta.schema_version` 控制一次性幂等回填：v1→v2 时执行 `_backfill_round1_data_for_round2`（回填历史订单的 `effective_commission_base`、`platform_commission_amount`、`agent_commission_amount`、`delivery_subsidy_amount`，回填总账 `store_id` / `tax_breakdown_json` / 佣金增量，并从历史 `ledger_entries` 与 `settlement_release_events` 重建 `account_pool_events`）；v2→v3 时执行 `_backfill_round2_data_for_round3`（补齐总账 `country`、`target_year`、`source_period`）。三轮演进均已使用真实 `round1 -> round2 -> round3` 快照在同一 SQLite 文件上端到端验证通过。
- **动态规则与协议覆盖、双时间线 `as_of` 设计**：
  - 所有时间戳通过 `money.parse_iso` 统一规范化为 UTC ISO 字符串与整数微秒时间戳 `*_us`，避免时区偏移导致的字符串比较错误。
  - 组织树（`org_versions`）、门店状态（`store_status_events`）、骑手档位（`rider_versions`）、国家规则（`rules`）、专属协议（`contracts`）、汇率（`fx_rates`）均采用版本追加模型；资金池变动全量追加 `account_pool_events`，营销预算全量追加 `campaign_events`，确保余额、`orgs/tree`、`campaigns`、`disputes`、`audit/snapshot` 在 `?as_of=` 时均能精确回放历史知晓态。
  - 会计期间关账后，由 `ledger_service.record_ledger_entry` 统一调用 `resolve_open_period` 强制寻址 `max(自然归属月, 系统记录月)` 起的首个开放月落账，从写入入口杜绝任何模块污染已封账月份。
- **模块拆分与刻意不做的过度抽象**：
  - 按领域边界拆分为 `money.py`、`db.py`、`schema.py`、`settlement_calc.py`、`org_service.py`、`rule_service.py`、`promo_service.py`、`ledger_service.py`、`order_service.py`、`risk_service.py`、`treasury_service.py`、`closing_service.py`、`report_service.py` 及薄网关层 `app.py`，纯计算逻辑（`settlement_calc.py`）与 SQLite 存储彻底解耦。
  - 未引入 ORM、事件总线或复杂插件注册框架，直接使用标准库 `sqlite3` 与显式服务组合，确保零第三方依赖、调试直观、SQL 性能可控。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：
  - `db.py` 开启 `WAL`、`busy_timeout=30000`（置于 `journal_mode=WAL` 之前以防启动竞态），所有资金与预算类写事务统一使用 `BEGIN IMMEDIATE` 获取写锁，串行化活动预算校验扣减（`reserve_and_record_order_coupons`）、单次券核销、提现余额检查冻结（`request_withdrawal`）与账户余额增量更新（`apply_balance_delta`），从根源避免读后写竞态。已通过 12 线程 20 并发抢券与 12 线程 20 并发提现压测验证（均精确放行 5 笔、拦截 15 笔）。
- **数据库索引与高频查询抑制设计**：
  - 围绕热点路径建立 20+ 复合索引（包括组织树双时间线、规则查找、订单释放与商家月度统计、总账按订单/币种/商家/国家期间/`target_year`、活动事件、协议查找、提现待凑单与资金池流水索引）。
  - 当前时点（无 `as_of`）账户余额查询直接 O(1) 读取 `account_balances` 物化表；组织树快照通过 SQLite 窗口函数 `ROW_NUMBER() OVER (PARTITION BY node_id ...)` 单次查询构建全树，避免逐节点 N+1 查询。
- **多步写链路中途故障注入与原子回滚保障**：
  - 保留并依赖 `db.py` 的 `TrackedCursor` 对每条 `INSERT`/`UPDATE`/`DELETE`/`REPLACE` 进行计数并在 `X-Fault-After-Writes` 命中时抛出 `FaultInjectedError`，同时在完单/取消、释放、退款、对账等关键路径显式调用 `check_stage_fault`。所有多步业务写入均包裹在单一 `DatabaseManager.transaction(immediate=True)` 中；遇业务冲突（如第二张券预算不足）抛出 `PromoConflictError` / `ConflictError` / `ValidationError`，确保触发 `conn.rollback()` 全量回滚，绝不留下半成品状态（已在 `complete_order`、`reconcile_bank_statements` 注入故障实测回滚完整）。
- **已知工程边界与局限**：
  1. `audit/snapshot` 在指定历史 `as_of` 时，`bank_statements` 列表中的 `status` 读取当前存储状态，未额外记录水单从 `UNMATCHED` 转为 `MATCHED` 的时间戳演化表。
  2. `treasury_service._find_subset_sum_ids` 采用整数最小单位动态规划字典；在单主体同币种同时挂起大量大额无解提现单时，最坏情况下状态数可能偏大（常规数十笔场景毫秒级完成）。
  3. 跨境订单若在售后退款中显式传入了与原单锁定汇率不同的 `fx_rate`，系统按新汇率换算并受结算币种累计实付上限约束，未单独拆设“汇兑损益”总账科目。
  4. `orgs/upsert` 允许父节点后到达的乱序注册，由查询时刻按双时间线解析树形关系；若传入不存在的 `store_id` 建单，默认视为 `ACTIVE` 门店状态。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 全程以 `Decimal` 计算与 `ROUND_HALF_UP` 舍入（HTTP 层用 `parse_float=Decimal` 解析），无浮点金额运算；多次部分 `ORDER_ABORTED` 退款采用累计目标轧差，退满 100% 时五方剩余净额精确归零；`FOOD_QUALITY` 类退款保持骑手 `rider_delta = 0` 且运费退款由商家吸收。 | `money.py`: `json_loads`, `allocate_proportional`, `q`; `settlement_calc.py`: `compute_goods_and_tax`, `calculate_completion_splits`, `calculate_refund_splits` | 核对 `CONTRACT.md` `ORD_1001`/`ORD_1002` 精确分账；执行 3 次分步 `ORDER_ABORTED` 退款（含 R1 老单）校验 `explain` 五方净额全为 `0.00`；检索全部 `.py` 文件确认无 `float` 算术。 |
| C2 | 三轮启动均通过 `ensure_schema` 执行幂等建表、`PRAGMA table_info` 检查后按需 `ALTER TABLE ADD COLUMN` 与按 `schema_version` 分版本数据回填（重建 `account_pool_events`、补齐佣金基数/纯佣金/`store_id`/`country`/`target_year`/`source_period`），不删表不丢历史数据。 | `schema.py`: `ensure_schema`, `ensure_column`, `_backfill_round1_data_for_round2`, `_backfill_round2_data_for_round3` | 先后启动真实 `snapshots/round1/app.py` → `snapshots/round2/app.py` → 终局 `app.py` 挂载同一 SQLite 文件（不调 `/admin/reset`），验证老单余额、退单、关账顺延与年度返点全部准确。 |
| C3 | 营销活动预算池扣减与多主体提现冻结均在 `BEGIN IMMEDIATE` 写事务内完成校验与更新，且 `normalize_entity_debt` 维持 `debt_balance * free_settled == 0` 互斥不变量，欠款期间拦截提现并在 `settlements/release` 或 `debt/clawback` 释放入账时自动优先抵债。 | `promo_service.py`: `reserve_and_record_order_coupons`; `treasury_service.py`: `request_withdrawal`; `ledger_service.py`: `apply_balance_delta`, `normalize_entity_debt`, `release_due_orders_for_scope`; `risk_service.py`: `clawback_debt` | 12 线程 20 并发抢券与 20 并发提现（限额仅够 5 单）均精确 5 个 `200`、15 个 `409`；增值扣费穿仓后验证提现返回 `409`、`clawback` 提前释放到期单并精确冲抵欠款；退汇本金释放不重复加 `settled_balance`。 |
| C4 | 佣金全面采用超额累进分段计费与“门店 > 商家 > 国家”协议覆盖；支持 `CLEAN_CUTOFF`/`ASSUME_LIABILITIES` 双模式门店过户（承债模式迁移 `PENDING` 担保款并重定向后续退款、争议与年度返点）；`record_ledger_entry` 内置 `resolve_open_period` 强制绕开已封账月，`source_period` 保证跨期清算不漏算。 | `settlement_calc.py`: `compute_marginal_commission`; `promo_service.py`: `resolve_effective_contract`; `treasury_service.py`: `transfer_store`, `resolve_effective_order_owner`; `ledger_service.py`: `resolve_open_period`, `record_ledger_entry`; `risk_service.py`: `settle_period_brackets`; `closing_service.py`: `close_period`, `recalculate_rebates` | 验证 `9000+3000` 跨档精确得出 `460.00/100.00`，退回 `9000` 后 `settle-brackets` 精准回补 `+80/+20/-100` 且封账后重复调用为 0 调整；验证 `ASSUME_LIABILITIES` 过户迁移在途款及后续退款/争议/返点归属新商家。 |
| C5 | 乱序到达的 `complete`/`cancel`、`refund` 与指定/未指定单号的银行水单分别暂存至 `pending_order_events`、`pending_refund_events` 与 `UNMATCHED` 水单表，等前置事件到达自动汇合并支持子集凑单；所有多步写事务统一由 `DatabaseManager.transaction` 包裹，故障注入或批次非法时完整回滚。 | `order_service.py`: `_stage_pending_event`, `_stage_pending_refund`, `_drain_pending_refunds_in_tx`; `treasury_service.py`: `_find_subset_sum_ids`, `_try_match_statement_in_tx`, `reconcile_bank_statements`; `db.py`: `DatabaseManager.transaction`, `check_stage_fault` | 实测先 `cancel`/`refund` 后 `create`/`complete` 自动汇合且幂等；先导入水单后发起提现自动核销为 `RECONCILED`；空 `withdrawal_ids` 自动从 `[10, 20, 35]` 凑出 `[10, 35]=44+1`；`atomic=true` 含负金额或 `X-Fault-After-Writes=1` 时完整回滚。 |
