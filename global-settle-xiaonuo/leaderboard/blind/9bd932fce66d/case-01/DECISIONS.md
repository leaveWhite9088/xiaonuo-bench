# 业务歧义决策与三轮演进架构说明（DECISIONS）

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. **三方券比例拆解与逐行分摊尾差闭合**：在 `pricing.py` 的 `split_coupon_shares` 与 `_allocate_amount_by_weights` 中，单张券先按 `platform_ratio / agent_ratio / merchant_ratio` 量化到币种最小货币单位，尾差归入出资比例最大方（避免零比例方误摊尾差）；随后按 `allowed_categories` 筛选正金额商品行，按原行金额占比分摊，尾差归入最大权重行，保证各行分摊之和严格等于券面总折扣。
  2. **税务处理与抽成基数解耦**：商家自担折扣（`merchant_ratio`）直接冲减商品成交对价与税基——含税价（`INCLUSIVE`）先从 `orig_amount - merch_discount` 中按行品类税率剥离内含税；价外税（`EXCLUSIVE`）先以 `orig_amount - merch_discount` 计税，若订单显式传入 `tax_charged` 则优先采信外部实收税额并按权重分摊至各品类行。平台与代理出资部分视作代顾客支付货款，默认不扣减商家抽成基数（即默认按扣减商家自担折扣后的不含税商品净额 `goods_net` 抽成，若规则 `ext_config.commission_base_mode == "GROSS_EX_TAX"` 则切换至原价不含税额 `gross_ex_tax`）。
  3. **取消订单返还券与预算池**：订单处于 `BEFORE_ACCEPT` 或零扣款全额无责取消时，在同事务中将预绑定单次券重置回 `ISSUED` 并向 `campaigns` 与 `campaign_budget_events` 退回平台+代理预算消耗及订单计数。
- **商业与税务理由**：
  - 税务上，商家自行让利属于商业折扣，依法降低增值税计税对价；而平台/代理补贴属于第三方代付促销，不影响商家应税销售额与正常佣金基数。逐行持久化 `LineSettlement`（原价、三方券分摊、净额、税额与顾客实付商品额）可让后续按行部分退款与月度分类税票具备可追溯的精确基线。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. **分阶段取消责任**：`BEFORE_ACCEPT` 或 `PLATFORM` 责任全额退款五方归零；`MERCHANT` 责任在 `RIDER_PICKED_UP` 阶段顾客全退、商家赔付骑手 `rider_base_fee`（不含附加费与金牌加成，五方和为 `0`），其余阶段归零；`CUSTOMER` 责任在 `PREPARING` 留存 `30%` 商品额（含对应税款）并退全额运费，在 `RIDER_PICKED_UP` 留存 `50%` 商品额与 `100%` 顾客运费并全额支付骑手配送收入（含附加费与金牌加成）。
  2. **售后退款责任分界**：`GOODWILL` 关怀赔付仅由平台承担（税款、商家、代理、骑手均不动）；`FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY` 商家责任退款绝不扣减骑手收入，若退还顾客配送费则由责任商家承担运费窟窿；`ORDER_ABORTED` 按退还运费比例同步回冲骑手收入。
  3. **累计轧差归零铁律**：在 `pricing.py` 的 `calculate_refund_split` 中不直接按“单次退额 × 费率”独立舍入，而是维护逐行累计已退金额与累计回冲状态，每次按“新累计应退 − 历史已退”求增量；当累计商品或整单退满 `100%` 时直接锚定初始全额（`orig_tax_total`、`orig_plat_comm`、`orig_agent_comm`、`orig_rider_net`），`merchant_delta` 作五方守恒闭合项，保证任意多次部分退款满退后五方剩余净额精确归零（`"0.00"` 或 `"0"`），无 ±1 分尾差死账。
  4. **待结算池在途单退款联动**：对尚处 `PENDING` 状态的订单退款时，同步更新 `orders.pending_splits_json`，确保后续 `settlements/release` 仅结转退款后剩余的真实待释放金额，不会将 `pending_balance` 扣成负数。
- **商业理由与权衡**：
  - 独立舍入在 3 次 `33.33%` 退款下必然产生 ±1~2 分舍入死账；累计轧差法以极低的状态开销（每单保留累计已退向量）换取了绝对零尾差与可审计的逐笔冲正流水。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. **Round 1 → Round 2 阶梯演进与超额累进**：Round 2 起采用类似个税的超额累进分段计费（`calculate_progressive_commission`），按 `[prior_gmv, prior_gmv + order_base)` 计算累计分段佣金之差并统一量化，避免跨档订单单笔两次舍入。
  2. **跨单退单跌破门槛联动回补**：`periods/settle-brackets` 按该月全量已完成单的最终有效净成交额（扣除已退商品基数）重算全月应缴超额累进佣金，减去已落账净佣金与历史阶梯调整（`bracket_merchant_adjustments`），生成三方零和 `ADJUSTMENT` 分录，支持任意重跑幂等。
  3. **多资金池与穿仓欠款语义**：`settled_balance` 记累计已释放结算净额，`pending_withdrawal` 记提现中锁定本金，`withdrawn_total` 记已对账出款本金，`frozen_balance` 记争议风控冻结额（允许超额挂冻）；`available_balance = 0`（若 `debt_balance > 0`）否则 `max(0, settled_balance - frozen_balance - withdrawn_total - pending_withdrawal)`。
  4. **欠款产生与追偿顺序**：外部主体发生负向已结算扣款（售后退款、争议罚没、增值扣费、阶梯回补、退汇手续费）时，仅当扣款超过未提现已结算净结余（`settled_balance - withdrawn_total - pending_withdrawal`）时，将差额转入 `debt_balance`；后续任何正向结算释放、年度返点、退汇退回本金或 `debt/clawback` 追偿，均**优先全额冲抵 `debt_balance`**，填平后余款才恢复至 `settled_balance` 与 `available_balance`。调用 `debt/clawback` 时先扣可用已结算资金，再仅提前结转该商家名下已满担保期的待结算款（不动同单代理与骑手的待释放款，避免越权干扰其他主体）。
- **商业理由与权衡**：
  - 以“未提现已结算净结余”而非“扣除冻结额后的可用余额”作为穿仓阈值，能避免商户账上实际有钱但因争议临时冻结而被误判穿仓；仲裁结案时先解冻再扣罚，保证冻结款本身能直接抵付罚没款。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. **双模式门店过户**：两模式均通过 `org_changes` 双时间线自 `effective_from` 切换门店父节点。`CLEAN_CUTOFF` 保持过户前历史订单的在途待释放款、后续售后退款、订单争议及年终返点全部留在原发生商家；`ASSUME_LIABILITIES` 则在过户事务内直接将门店名下 `PENDING` 在途订单商家担保款从原商家 `pending_balance` 划转至新商家并更新 `pending_owner_merchant_id`，且通过 `OrgService.resolve_liability_owner` 按时间链解析过户后发生的售后退款、订单争议及年终返点重算归属（若后续再次发生 `CLEAN_CUTOFF` 则在切割点终止责任传导）。
  2. **跨境汇率锁定与点差分离**：跨境订单未显式传 `fx_rate` 时在建单阶段按不晚于下单日期的最新官方中间牌价 `rate` 锁定（无牌价则 `409` 拒单），后续退款未传 `fx_rate` 时严格沿用原单锁定汇率消除汇兑错配；跨币种提现按 `effective_rate = rate * (1 - spread_bps / 10000)` 折算打款金额并四舍五入至打款币种小数位，同币种提现不扣点差。
  3. **银行水单自动凑单与退汇入账**：银行实际划扣总额按 `paid_amount + bank_fee` 与提现单 `payout_amount` 之和比对；未传 `withdrawal_ids` 时通过 `find_deterministic_subset` 按申请时间确定性顺序做整数最小货币单位子集凑单（单笔优先 → 两笔 → 带后缀和剪枝与记忆化的确定性 DFS）；缺少提现单或未命中时入 `UNMATCHED` 池，待后续提现单到达自动触发配平。退汇支持 `PENDING` 与 `RECONCILED` 两态提现单，先退本金优先冲抵已有欠款，再扣退汇手续费并写入五方守恒的 `BANK_RETURN_FEE` 总账分录。
- **商业理由与权衡**：
  - 按申请时间排序并优先单笔/早单凑单，保证了银行合并打款无单号回单下的核销结果完全确定、可复现，且与退汇冲正、会计封账自动顺延路由完全闭环。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略（不删表、不丢老数据、老单新退）**：
  - 所有表结构初始化与升级集中在 `schema.py` 的 `init_or_migrate_schema` 中执行：新表统一 `CREATE TABLE IF NOT EXISTS`，既有表新增列统一经 `ensure_columns` 查询 `PRAGMA table_info` 后幂等执行 `ALTER TABLE ... ADD COLUMN` 并赋安全默认值，全程绝不 `DROP TABLE` 或清空已有行。
  - Round 1 老单天然缺少 Round 2/3 新增列（如 `line_settlement_json`、`platform_comm_settled`、`pending_splits_json`、`pending_owner_merchant_id`、`tax_breakdown_delta_json`），系统在 `RefundService._reconstruct_order_settlement_context`、`read_order_pending_splits`、`order_pending_merchant_owner` 与 `ReportService.get_merchant_invoice_preview` 中内置老单兼容重建路径：利用 Round 1 落盘的原始明细、规则快照与分账结果实时精确还原逐行税额与佣金基数，确保 Round 1 老单可直接参与 Round 2 多次部分退款/阶梯清算/税票预览与 Round 3 承债过户/封账/年终返点重算。
- **动态规则与协议覆盖（国家规则 vs 商家/门店专属协议、双时间线 `as_of`）设计**：
  - `RuleService.resolve_effective_rule` 在运行期合成生效规则，按**门店协议 > 商家协议 > 国家通用规则**顺序覆盖 `commission_tiers` 与 `settlement_delay_days`，其余税制与扩展参数继承自国家规则。
  - 组织树（`org_changes`）、规则（`rules`）、协议（`contract_overrides`）、汇率（`fx_rates`）、资金池（`account_movements`）、活动预算（`campaign_budget_events`）与总账（`ledger_entries`）全部采用不可变事件追加 + 规范化 UTC ISO 时间戳（`canonical_ts`）双时间线模型，任意 `as_of` 查询严格按 `recorded_at <= as_of` 精确还原历史知晓态。
- **模块拆分与刻意不做的过度抽象**：
  - 按业务边界清晰拆分为 15 个职责单一的标准库模块：`app.py`（薄 HTTP 网关）、`db.py`（SQLite WAL/事务/故障钩子）、`money.py`（纯 Decimal 与 UTC 时间）、`schema.py`（非破坏性在线迁移）、`pricing.py`（纯函数计费与退款轧差引擎）、`org_service.py`（组织/门店/骑手/RBAC/过户）、`rule_service.py`（国家规则与专属协议）、`fx_service.py`（牌价与点差）、`promo_service.py`（活动预算与券）、`ledger_service.py`（总账/资金池/释放/关账路由）、`order_service.py`（订单生命周期与乱序汇合）、`refund_service.py`（退款与骑手补贴）、`risk_service.py`（争议/增值费/追偿/月度阶梯）、`payout_service.py`（提现/银行对账/退汇）、`closing_service.py`（关账/年度返点/审计快照）、`report_service.py`（多视角报表）。
  - 刻意不做 ORM 框架、抽象仓储工厂或事件总线类层级，让每条业务事务链路在单个服务方法内一目了然、易于审计事务边界与锁粒度。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：
  - 所有资金/预算/配额写路径（`create_order` 抢券扣预算、`request_withdrawal` 账户提现、`import_bank_statements` 核销、`create_refund` 退款校验与 `resolve_dispute` 罚没）统一包裹在 SQLite `BEGIN IMMEDIATE` 事务内（`db.py` 中 `DatabaseManager.transaction(immediate=True)`），并仅在初始化/重置时配置一次 `PRAGMA journal_mode=WAL` 避免每连接切换 WAL 引发的锁争抢，同时对偶发 `database is locked` 提供带抖动退避的重试。所有只读查询使用 `read_connection()` 走 WAL 快照读，不阻塞写事务。
- **数据库索引与高频查询抑制设计**：
  - 为高频过滤键建立联合索引（如 `idx_orders_release`、`idx_orders_merchant_period`、`idx_orders_pending_owner`、`idx_ledger_merchant_period`、`idx_acct_mov_entity_ccy_rec`、`idx_withdrawals_entity_payout`、`idx_fx_rates_lookup` 等）。
  - 严禁 N+1 查询：组织树与 RBAC 鉴权用单条窗口函数 SQL（`ROW_NUMBER() OVER (PARTITION BY node_id ...)`）一次性拉取快照；当前账户余额通过同事务同步更新的物化表 `account_balances` 实现 O(1) 单行读取（仅 `as_of` 时间旅行时查 `account_movements`）；批量释放与批量写流水使用 `IN (...)` 批量拉取余额与 `executemany` 批量落盘；`audit/snapshot` 整库导出仅执行固定常数次 SQL（约 10 条）。
- **多步写链路中途故障注入与原子回滚保障**：
  - 保持并兼容 `db.py` 的 `TrackedCursor`（`X-Fault-After-Writes`）与命名故障点 `check_stage_fault`（在结算、释放、退款、争议结案、欠款追偿、阶梯清算、提现、批量对账、退汇、年终重算的多步写入中段均埋设检查点）。任何异常触发时 `DatabaseManager.transaction` 立即执行 `ROLLBACK`，确保订单、总账、资金池流水、物化余额、优惠券、活动预算与银行水单状态全链路强一致回滚。
- **已知工程边界与局限（诚实披露）**：
  1. **SQLite 单写锁吞吐上限**：依赖 SQLite `BEGIN IMMEDIATE` 串行化写事务在单机高并发场景下能确保零超扣、零超支与严格一致性，但在极高并发写入压力下吞吐上限受限于 SQLite 单文件写锁，若迁移至分布式多实例生产环境需替换为 PostgreSQL 行级 `SELECT ... FOR UPDATE` 或乐观版本号锁。
  2. **银行水单无单号凑单的最坏复杂度**：`find_deterministic_subset` 通过单笔/两笔快速路径 + 后缀和剪枝 + 死状态记忆化在常规几十笔待核销提现单下可在毫秒内完成，但若单一主体同时积压上百笔金额高度分散的未核销大额提现单，子集和搜索在最坏无解输入下仍有计算开销增长风险。
  3. **纯 Decimal 聚合的内存扫描**：为彻底杜绝 SQLite `SUM()` 浮点精度污染，所有金额汇总均在 Python 中逐行用 `Decimal` 累加；当单个商户历史分录达百万级时，建议引入按会计月物化的定点数整数最小单位汇总表以降低内存开销。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | **全科目总账五方守恒与多次部分退款零尾差归零**：全代码零 `float` 与零 SQL `SUM()` 金额运算；所有完单、取消与退款经 `assert_five_party_conservation` 及总账入口 `append_ledger_entry` 双重强制校验五方之和等于 `customer_cash_delta`；退款采用逐行累计轧差算法，满退 100% 时五方净额精确归零无 ±1 分尾差。 | `pricing.py`: `assert_five_party_conservation`、`compute_goods_and_tax`、`calculate_refund_split`；`ledger_service.py`: `LedgerService.append_ledger_entry` | 构造 Round 1 含多税率商品与金牌骑手的老单，在 Round 2/3 上连续发起 3 次 `33.33%` `ORDER_ABORTED` 部分退款至满退，验证 `orders/explain` 五方净额与分类税额全部精确归零（`"0.00"`），且全库无 `float(` / SQL `SUM(`。 |
| C2 | **三轮在线 SQLite 非破坏性 Schema 迁移与老单无损兼容**：`init_or_migrate_schema` 绝不删表清空既有数据，通过 `ensure_columns` 读取 `PRAGMA table_info` 幂等补列；Round 1 创建并完单的老单在升级至 Round 2/3 后可直接通过 `_reconstruct_order_settlement_context` 与 `read_order_pending_splits` 无损执行多次部分退款、担保释放、税票预览、承债过户与年终返点重算。 | `schema.py`: `ensure_columns`、`init_or_migrate_schema`；`refund_service.py`: `RefundService._reconstruct_order_settlement_context`；`ledger_service.py`: `read_order_pending_splits`、`order_pending_merchant_owner` | 在同一 SQLite 文件上依次启停 `snapshots/round1/app.py` → `snapshots/round2/app.py` → `workspace/app.py`（零 `/admin/reset`），验证 R1 老单跨三轮数据完好、部分退款/释放后 `pending_balance` 精确清零、承债过户及年终返点准确生效。 |
| C3 | **营销活动预算池与账户提现高并发防超扣及穿仓欠款自动冲抵**：`BEGIN IMMEDIATE` 原子写事务配合 WAL 初始化优化，严格串行校验活动 `budget_cap`、单次券状态、提现 `debt_balance == 0` 与 `available_balance` 上限；负向已结算扣款穿仓部分自动记入 `debt_balance`，正向释放、退汇退本金与 `debt/clawback` 均优先冲抵欠款。 | `db.py`: `DatabaseManager.transaction`；`promo_service.py`: `PromoService.reserve_coupons_for_order_tx`、`release_coupons_for_cancel_tx`；`payout_service.py`: `PayoutService.request_withdrawal`、`process_bank_return`；`ledger_service.py`: `LedgerService.plan_settled_delta`；`risk_service.py`: `RiskService.clawback_debt` | 20 线程并发抢 35.00 预算池（单单 7.00）验证恰好 5 笔 200 / 15 笔 409 且余额为 `"0.00"`；15 线程并发从 162.00 余额各提 50.00 验证恰好 3 笔 200 / 12 笔 409；欠款 20.00 下提现被 409 拦截，退汇 50.00 + 手续费 5.00 后精确清偿欠款并余 25.00 可用。 |
| C4 | **超额累进阶梯回补、双模式门店过户与封账期自动顺延路由**：分段累进计佣配合月度 `settle-brackets` 退单跌破门槛回补；`transfer_store` 与 `resolve_liability_owner` 精确区分 `CLEAN_CUTOFF`（老单归原商家）与 `ASSUME_LIABILITIES`（在途待结算款划转新商家，过户后退款/争议及年终返点整体承接）；`append_ledger_entry` 内置 `resolve_open_period` 硬防线，确保所有已关账期间永不被写入且年度重算自动路由至首个未关账月。 | `pricing.py`: `progressive_commission_cumulative_exact`、`calculate_progressive_commission`；`risk_service.py`: `RiskService.settle_brackets`；`org_service.py`: `OrgService.transfer_store`、`resolve_liability_owner`；`ledger_service.py`: `resolve_open_period`；`closing_service.py`: `ClosingService.close_period`、`recalculate_rebates` | 构造跨越 10000 门槛的两单并全退首单验证阶梯回补 `(-100/+80/+20)` 及重跑幂等；同库对比 `S_ASSUME` 与 `S_CLEAN` 两门店过户后在途款、退款、争议与年终返点归属；关闭 `2026-01` 与 `2027-01` 后验证迟到退款落 `2026-02`、年终重算落 `2027-02` 且关账期分录数零变动。 |
| C5 | **多阶段乱序事件暂存汇合、无单号水单凑单与中途故障完整回滚**：支持 `complete`/`cancel` 早于 `create`、`refund` 早于 `complete`、银行回单早于 `withdrawals/request` 的乱序暂存与到达自动汇合，以及无单号银行水单的确定性子集凑单；多步事务全面接入 `X-Fault-After-Writes`、`X-Fault-Inject` 与 `atomic=true` 整批回滚。 | `order_service.py`: `OrderService._buffer_pending_event_tx`、`create_order`；`refund_service.py`: `RefundService.create_refund`、`apply_pending_refunds_tx`；`payout_service.py`: `find_deterministic_subset`、`import_bank_statements`、`_reconcile_unmatched_statements_tx`；`db.py`: `TrackedCursor`、`check_stage_fault` | 实测先 `cancel` 后 `create`、先 `refund` 后 `create+complete`、先 `bank-statements(UNMATCHED)` 后 `withdrawals/request` 自动汇合核销、多笔提现无单号凑单、`atomic=true` 含负金额整批回滚，以及在完单/退款/提现注入 `X-Fault-After-Writes` 与 `X-Fault-Inject` 后返回 500 且数据库零脏写。 |
