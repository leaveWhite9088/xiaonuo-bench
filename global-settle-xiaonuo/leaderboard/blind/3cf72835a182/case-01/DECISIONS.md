# 业务歧义决策与三轮演进架构说明（DECISIONS）

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  - 全链路严禁使用 `float`，所有金额与税率通过 `money.py` 中的 `Decimal`（`ROUND_HALF_UP`）按国家规则 `currency_decimals` 定点量化。
  - 三方联合券（`platform_ratio + agent_ratio + merchant_ratio == 1`）中，仅商家出资部分（`merchant_share`）按命中品类（`allowed_categories`，为空则全部正额行）的商品原价占比分摊到明细行并压低计税基数；尾差归入最后一行以确保分摊总和严格等于券面商家承担额。
  - 平台与代理出资部分（`platform_share`、`agent_share`）从各自净收入中扣减，默认不压低商家抽成基数（抽成基数默认取扣减商家自担券后的不含税净额 `goods_net_after`，并支持 `ext_config.commission_base_mode = "GROSS_EX_TAX"` 切换）。
- **商业与税务理由**：商家自担折扣本质上是价格折让，直接减少商品成交对价与增值税税基；平台/代理补贴属于第三方代付，商家实得对价未减，因此不冲减税基与抽成基数。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  - 取消订单：`BEFORE_ACCEPT` 或 `PLATFORM` 责任全额归零（`BEFORE_ACCEPT` 同步退回已核销单次券并释放活动预算占用）；`MERCHANT` 责任仅在 `RIDER_PICKED_UP` 时由商家赔付骑手 `rider_base_fee`；`CUSTOMER` 责任按 `PREPARING`（30% 商品额，退运费）与 `RIDER_PICKED_UP`（50% 商品额 + 100% 顾客运费，骑手拿全额配送收入）拆分。
  - 多次部分退款：当累计退款额等于原单 `customer_paid` 且原因为 `ORDER_ABORTED` 时，直接对账本中该单剩余五方净额取反轧差，保证五方剩余余额精确归零；`FOOD_QUALITY` / `MISSING_ITEM` / `MERCHANT_DELAY` 保持 `rider_delta = 0`，未追回的运费由商家吸收；`GOODWILL` 全额由平台承担。
- **商业理由与权衡**：逐笔比例舍入在多次部分退款后极易残留 ±1 分尾差，在满额退单时直接基于账本剩余净额轧差是消除死账最可靠的工程方案。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  - 第 2 轮起抽成全面升级为超额累进分段计费（`campaigns.calc_progressive_commission`），按 `[cum_gmv_before, cum_gmv_before + this_gmv)` 与各阶梯区间求交集分段累加，协议优先级为 `STORE > MERCHANT > 国家规则`。
  - 月末调用 `periods/settle-brackets` 时，按商家当月扣除退款后的真实有效净 GMV 重算全月应缴佣金，与账本已记佣金求差写入 `ADJUSTMENT` 分录（三方变动和为 `0`）。
  - 账户余额查询（`ledger.get_account_balance`）实时计算 `net_settled = settled_balance - withdrawn_total - pending_withdrawal`：若 `< 0` 则 `debt_balance = -net_settled` 且 `available_balance = 0`；风控调用 `debt/clawback` 时先提前释放该商家已满担保期的 `PENDING` 订单，再实时重算剩余欠款。
- **商业理由与权衡**：由不可变总账实时聚合资金池状态，避免了多处冗余余额字段漂移导致账实不符。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  - `CLEAN_CUTOFF` 仅自 `effective_from` 起切换组织树父节点，历史订单及其待释放款/退款/返点仍归原商家；`ASSUME_LIABILITIES` 在切换组织树的同时，将该门店仍处于 `PENDING` 状态的在途订单及对应待释放账本分录的归属切换至新商家与新代理，并在年末 `rebates/recalculate` 时将该门店全年订单并入新商家核算。
  - 跨币种提现按 `effective_rate = rate * (1 - spread_bps / 10000)` 折算 `payout_amount`；银行回单按 `paid_amount + bank_fee` 与提现单 `payout_amount` 核对，未传 `withdrawal_ids` 时按申请时间顺序做确定性子集和搜索（`treasury._find_subset_match`）；退汇冲正将提现状态置为 `RETURNED` 并写入 `BANK_RETURN_FEE` 总账分录。
- **商业理由与权衡**：银行回单可能早于提现请求到达或合并打款，暂存 `UNMATCHED` 并在新提现到达时自动触发重匹配，兼顾乱序容错与确定性对账。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：
  - `schema.py` 中的 `init_schema` 全程使用 `CREATE TABLE IF NOT EXISTS` 与 `CREATE INDEX IF NOT EXISTS`，绝不 `DROP TABLE`；对已有表（如 `orders`、`ledger_entries`）的新增字段统一通过 `_ensure_column` 查询 `PRAGMA table_info` 后幂等执行 `ALTER TABLE ... ADD COLUMN`，确保挂载 R1/R2 历史库直接升级无损兼容。
- **动态规则与协议覆盖（双时间线 `as_of`）设计**：
  - 组织变更（`org_changes`）、门店状态（`store_status_events`）、骑手档案（`rider_profiles`）、国家规则（`rules`）、协议覆盖（`contract_overrides`）、汇率（`fx_rates`）均采用追加式历史记录表，查询时按 `effective_from` 与 `recorded_at <= as_of` 双时间线过滤。
- **模块拆分与刻意不做的过度抽象**：
  - 按业务领域拆分为 10 个独立模块：`money.py`（定点算术与时间）、`schema.py`（幂等建表与迁移）、`orgs.py`（组织树/门店/骑手/RBAC）、`rules.py`（规则发布与查询）、`ledger.py`（总账不变量/释放/资金池/期间路由）、`orders.py`（订单生命周期与分账）、`campaigns.py`（活动预算/券/专属协议/超额累进）、`refunds.py`（售后退款与运费补差）、`risk_vas.py`（争议/增值费/追偿/月度阶梯清算）、`reports.py`（多视角报表）、`treasury.py`（汇率/过户/提现/银行对账与退汇）、`periods_audit.py`（关账/年度返点重算/HQ 审计快照），由 `app.py` 统一装配 HTTP 路由与事务边界。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：
  - 所有写接口均通过 `db.DatabaseManager.transaction(immediate=True)` 开启 SQLite `BEGIN IMMEDIATE` 事务（配合 `WAL` 模式与 `busy_timeout=30000`），在事务内串行校验并扣减营销活动预算池（`campaigns.budget_used`）、单次券核销状态（`coupons.status`）及账户可用余额提现（`withdrawals`），杜绝并发超支与负余额。
- **数据库索引与高频查询抑制设计**：
  - 在 `orders(merchant_id, status, completed_at)`、`orders(country, status, funds_stage)`、`ledger_entries(order_id / merchant_id / agent_id / rider_id)`、`disputes(merchant_id, currency, status)`、`withdrawals(entity_id, currency, status)` 等高频查询维度建立复合索引。
- **多步写链路中途故障注入与原子回滚保障**：
  - 复用 `db.py` 的 `TrackedConnection` 与 `check_stage_fault("FAIL_MID_SETTLEMENT")`，任意多步写入中途触发 `FaultInjectedError` 或批量导入 `atomic=true` 触发 `BatchValidationError` 时，`transaction()` 上下文管理器自动执行 `conn.rollback()`，确保零脏数据残留。
- **已知工程边界与局限（诚实披露）**：
  - 银行回单自动凑单（`treasury._find_subset_match`）采用确定性 DFS 子集搜索，在单主体待核销提现单极多时最坏复杂度为指数级；目前满足常规批量规模，若未来单主体待核销单数极大可引入动态规划或金额上限剪枝优化。
  - `orders/create` 跨境异币种自动换算目前以 `order_currency` 与 `settlement_currency` 汇率字段 `fx_rate_used` 记录为主，暂未对每行明细原币金额做二次跨币种折算重构。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 所有总账分录写入前强制校验五方守恒（`merchant + platform + agent + rider + tax == customer_cash`），且 `ORDER_ABORTED` 满额退款直接对剩余账本净额取反实现零尾差归零 | `ledger.py::add_ledger_entry`、`refunds.py::_apply_refund_to_completed_order` | `smoke_public.py` 完单与退款核验，违背守恒直接抛出 `ValueError` |
| C2 | 三轮在线 SQLite 非破坏性 Schema 迁移：全部表幂等建表，已有表新增列通过 `PRAGMA table_info` 检查后动态 `ALTER TABLE ADD COLUMN`，绝不删表 | `schema.py::init_schema`、`schema.py::_ensure_column` | 三轮快照演进（R1 → R2 → R3）同库升级验证 |
| C3 | 营销活动预算池与账户提现均在 `BEGIN IMMEDIATE` 原子事务内校验并更新，预算超支、重复核销券、存在 `debt_balance` 或超额提现均拦截返回 `409` | `campaigns.py::apply_coupons_on_create`、`treasury.py::request_withdrawal`、`app.py::SettlementApplication` | `smoke_public.py` 活动扣减、提现与余额查询验证 |
| C4 | 超额累进分段抽成支持 `STORE > MERCHANT > 国家规则` 覆盖，年末返点重算与所有新分录自动跳过已关账期间路由至首个未关账会计月 | `campaigns.py::calc_progressive_commission`、`campaigns.py::get_effective_contract`、`ledger.py::resolve_open_period`、`periods_audit.py::recalculate_rebates` | `smoke_public.py` 关账、跨期落账与年度返点重算验证 |
| C5 | 乱序 `complete`/`cancel`/`refund` 到达时分别暂存 `pending_order_events` 与 `pending_refunds` 返回 `202`，待前序事件到达自动汇合；`atomic=true` 水单批次遇非法数据抛出 `BatchValidationError` 整批回滚 | `orders.py::create_order`、`orders.py::complete_order`、`refunds.py::create_refund`、`refunds.py::process_pending_refunds`、`treasury.py::import_bank_statements` | `smoke_public.py` 全链路 38 接口回归验证 |
