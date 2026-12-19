# 业务歧义决策与三轮演进架构说明（DECISIONS）

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：
  1. 全链路禁止二进制浮点运算（`decimal_utils.parse_decimal` 显式拒绝 `float`、`bool`、`NaN`/`Inf`），所有金额统一使用 `Decimal` + `ROUND_HALF_UP` 按国家规则 `currency_decimals` 量化并以定点数字符串落盘与输出（EUR/SGD 2 位、JPY 0 位）。
  2. 商品税率按明细行 `category` 查 `category_tax_rates`，未命中回退 `default_tax_rate`（兼容 `tax_rate` 简写）。`INCLUSIVE` 含税价按 `amt - round(amt / (1 + rate))` 逐行剥离税款；`EXCLUSIVE` 价外税按 `round(amt * rate)` 逐行计税；若订单显式传入 `tax_charged`，则优先采信该总税额并按各行理论税额权重比例分摊至 `tax_breakdown`，尾差由最大权重项吸收。
  3. 联合补贴券出资拆解采用 `merchant = round(disc * m_ratio)`、`agent = round(disc * a_ratio)`、`platform = disc - merchant - agent`（平台吸收分摊尾差保证三方之和严格等于券面总额）。折扣仅在 `allowed_categories` 命中的正金额商品行（未限定则全部正金额行）间按原价占比分摊，尾差闭合至最大权重行。
  4. **税务与抽成基数**：商家自担折扣（`merchant_ratio` 部分）直接冲减各行成交对价与税基；平台与代理补贴视为代客支付，不冲减税基也不扣减商家商品净额。默认抽成与 GMV 基数为扣除商家自担券后的不含税商品净额；若规则配置 `ext_config.commission_base_mode = "GROSS_EX_TAX"`，则切换为扣券前的毛不含税商品额。
  5. **金牌骑手激励**：仅对 `rider_base_fee` 乘以 `ext_config.gold_rider_bonus_rate`（默认 `0.10`），不对距离/天气/夜间附加费叠加；配送补贴差额 `rider_net - customer_delivery_fee` 由平台净额吸收（若顾客实付运费高于骑手应得则为负补贴回冲平台），保障五方变动之和严格等于 `customer_paid`。
- **商业与税务理由**：增值税应以商家实际获得的含税/不含税销售对价计税；平台/代理补贴在会计上属于第三方代付促销对价，因此商家自担折让减税基而平台券不减税基，且能从代数上自然维持五方守恒恒等式 `merchant_net + platform_net + agent_net + rider_net + tax_amount == customer_paid`。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：
  1. **取消裁定**：`BEFORE_ACCEPT` 或 `fault_party = "PLATFORM"` 全额退款（五方全 `0`，并退回绑定单次券与活动预算）；`MERCHANT` 责任在 `RIDER_PICKED_UP` 阶段顾客全额退款，骑手仅获 `rider_base_fee`（不含金牌加成及附加费）且由商家赔付（商家负、骑手正、总和 `0`），其他商家责任阶段全 `0` 并退券；`CUSTOMER` 责任在 `PREPARING` 留存 30% 商品额（运费全退、骑手 `0`），在 `RIDER_PICKED_UP` 留存 50% 商品额加 100% 顾客实付运费（骑手照拿含附加费与金牌加成的全额配送费）。
  2. **多次部分售后退款累计轧差**：每笔订单记录原结算基数及累计已退商品额、运费、税额、各品类税额、平台/代理佣金、券补贴、骑手净得、配送补贴与 GMV 基数。每次部分退款以 `累计目标值 - 已退累计值` 计算当次变动；当累计商品退款达到顾客实付商品额 100%（且运费退满 100%）时，累计比例锁定为精确的 `Decimal("1")`，强制将各科目累计目标对齐至原单实值，由 `merchant_delta` 吸收末次精确差额，保证退满 100% 后五方净额全部归零。
  3. **责任归属**：`ORDER_ABORTED` 同步按累计运费退款比例回冲骑手与平台配送补贴；`FOOD_QUALITY` / `MISSING_ITEM` / `MERCHANT_DELAY` 保持 `rider_delta = 0`，若同时退还顾客运费，窟窿由 `merchant_delta` 自动承担；`GOODWILL` 全部由平台承担，不动商家、代理、骑手、税额与 GMV。
- **商业理由与权衡**：逐次独立四舍五入在连续奇数分退款下极易遗留 ±1 分钱死账，改为累计比例轧差可彻底消除尾差；区分履约中止与商家品控售后保护了已履约骑手收益，也避免平台无故承担商家责任带来的运费损失。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：
  1. **超额累进分段计费**：自 Round 2 起，`rule_service.compute_progressive_commission` 将当单计费区间 `[prior_monthly_gmv, prior_monthly_gmv + commission_base)` 按排序后的 `[min_gmv, max_gmv)` 档位逐段切片求和后再统一量化一次，避免跨档位多次舍入累积误差。
  2. **退单跌破门槛回补**：退款分录记录 `origin_period` 为原单完单月份，且实时累计扣减 `orders.refunded_comm_base_total` 与 `refunded_plat_comm_total` / `refunded_agent_comm_total`。调用 `periods/settle-brackets` 时按该月最终净有效 GMV 从 `0` 重算全月应缴超额累进佣金，扣除已收净佣金及该月已有 `ADJUSTMENT` 分录，仅生成净差额 `ADJUSTMENT` 分录（跨 `settlement_id` 亦自然幂等）。
  3. **穿仓欠款与追偿**：`ledger_service.compute_entity_balances_in_tx` 以实时推导方式定义 `net_settled = settled_balance - withdrawn_total - pending_withdrawal`；若 `< 0`，`debt_balance = -net_settled` 且 `available_balance = 0`；否则 `debt_balance = 0`、`available_balance = max(0, net_settled - frozen_balance)`。调用 `settlements/release` 自动自然冲抵欠款；调用 `debt/clawback` 时先提前释放商家名下满足 `release_eligible_at_key <= recorded_at_key`（含 `ASSUME_LIABILITIES` 承接订单）的 `PENDING` 单，再重算 `recovered_amount` 与 `remaining_debt`。
- **商业理由与权衡**：由总账、释放记录、争议冻结与提现状态实时合成余额与欠款，避免了多张余额快照表之间因并发或回滚导致的状态撕裂，且原生支持任意 `as_of` 历史知晓时点还原。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：
  1. **门店过户**：`org_service.transfer_store` 追加 `org_history` 新归属节点并写入 `store_transfers`，永不覆盖历史 `orders.merchant_id`（保留 `merchant_id_at_occurrence`）。
     - `CLEAN_CUTOFF`：仅影响 `effective_from` 之后的新订单；历史在途单、过户后退款/争议及年度返点仍归原商家与原代理。
     - `ASSUME_LIABILITIES`：将过户前已建单且仍处 `PENDING` 的订单登记入 `store_transfer_pending_orders` 并更新 `orders.liability_merchant_id` / `liability_agent_id`；查询余额时对 `recorded_at_key <= transfer.recorded_at_key` 且 `affects_pending = 1` 的在途分录动态重定向至新商家/新代理（不篡改已关账期间的历史分录！）；`occurred_at >= effective_from` 的售后退款与关联争议直接写入新商家/新代理名下；年末 `rebates/recalculate` 将门店全年订单合并至新商家核算。
  2. **汇率与点差**：跨币种下单未传 `fx_rate` 时自动锁定不晚于 `ordered_at[:10]` 的中间牌价 `rate`（缺失返回 `409`）；售后退款未传 `fx_rate` 时复用原单锁定 `fx_rate`。跨境提现按 `effective_rate = rate * (1 - spread_bps / 10000)` 折算并量化至打款币种小数位。
  3. **银行水单核销与退汇**：核销总额严格按 `paid_amount + bank_fee == sum(payout_amount)` 比对。指定 `withdrawal_ids` 若存在尚未到达系统的提现单则暂存 `UNMATCHED` 并在新提现到达时自动补偿重试；未指定 `withdrawal_ids` 时使用确定性深度优先子集和搜索（按 `requested_at` 升序优先匹配更早提现单）。退汇无论原单处于 `PENDING` 还是 `RECONCILED` 均置为 `RETURNED` 释放本金回 `settled_balance`，并按原结算币种写入 `BANK_RETURN_FEE` 分录（对应主体与 `customer_cash_delta` 均记 `-return_fee`）。
- **商业理由与权衡**：用 `store_transfer_pending_orders` 动态重定向在途权益，既满足了 `ASSUME_LIABILITIES` 承债交割与 `as_of` 回溯，又严守了已关账会计期间分录不可篡改的财务审计铁律。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：`schema.py` 采用 `CREATE TABLE IF NOT EXISTS` 与基于 `PRAGMA table_info` 的幂等 `ensure_column`（`ALTER TABLE ... ADD COLUMN`）增量升级，全程无任何 `DROP TABLE` 或清库操作（仅 `/admin/reset` 会调用 `reset_database`）。`schema_version` 从 `1 → 2 → 3` 平滑演进；Round 2 针对 Round 1 遗留老订单在 `order_service._hydrate_order_for_refund` 与 `finance_service._hydrate_r1_commissions` 中动态回填原分账与佣金基数；Round 3 对存量分录仅幂等回填 `country IS NULL` 的元数据字段而不触碰任何金额。已通过实际依次挂载 `snapshots/round1 → snapshots/round2 → workspace` 同一 SQLite 文件的端到端升级测试验证。
- **动态规则与协议覆盖、双时间线 `as_of` 设计**：`rule_service.resolve_effective_rule` 实现 `门店专属协议 > 商家专属协议 > 国家通用规则` 优先级；所有组织、状态、骑手、规则、协议、牌价与过户记录均使用 `effective_from_key` 与 `recorded_at_key`（统一归一化为固定宽度 UTC ISO 微秒字符串 `YYYY-MM-DDTHH:MM:SS.ffffffZ`）支持双时间线检索。所有总账写入统一经 `treasury_service.resolve_open_period` 路由，若自然归属月已关账则自 `max(自然归属月, 记录月)` 顺延至首个未关账月。
- **模块拆分与刻意不做的过度抽象**：拆分为职责清晰的 10 个模块：`decimal_utils.py`、`schema.py`、`org_service.py`、`rule_service.py`、`campaign_service.py`、`settlement_engine.py`（零 I/O 纯函数）、`ledger_service.py`、`finance_service.py`、`order_service.py`、`treasury_service.py` 与极薄入口 `app.py`。刻意未引入外部依赖、内存状态缓存或复杂事件总线，全部真相直接来自 SQLite，避免 `/admin/reset` 与多线程场景下的缓存一致性问题。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：所有写操作（下单扣减活动预算与单次券、提现可用余额校验与冻结、银行批量核销、退款与欠款追偿）均在 `DatabaseManager.transaction(immediate=True)` 开启的 SQLite `BEGIN IMMEDIATE` 事务内执行，配合 WAL 模式与 `busy_timeout=30000`。营销券使用 `UPDATE coupons SET status='USED' ... WHERE status='ISSUED'` 并校验 `rowcount == 1`；预算与可用余额在持写锁期间读取并校验，杜绝并发竞态超支/超扣（已通过 15 并发抢活动预算池与 10 并发提现压测验证）。
- **数据库索引与高频查询抑制设计**：在 `org_history`、`store_status_history`、`rider_history`、`rules`、`contract_overrides`、`orders`、`ledger_entries`（按 `order_id`、`currency+merchant_id`、`currency+agent_id`、`currency+rider_id`、`period+currency`、`country+period`、`merchant_id+currency+origin_period`）、`campaign_usages`、`withdrawals`、`bank_statements`、`fx_rates`、`store_transfers` 与 `store_transfer_pending_orders` 上建立联合索引；组织树与 `CURRENT` 归属账本均批量加载快照并在内存构建邻接表/缓存，消除逐行 N+1 查询。
- **多步写链路中途故障注入与原子回滚保障**：保留 `db.py` 的 `TrackedCursor` 与 `request_scope` 拦截机制，同时在下单、结算、退款、提现与批量水单核销的关键写点接入 `check_stage_fault`；任何 `X-Fault-After-Writes`、`X-Fault-Inject` 或 `atomic=true` 批量校验异常均直接触发事务 `ROLLBACK` 返回对应 `500`/`400`，确保库内零半成品状态。
- **已知工程边界与局限（诚实披露）**：
  1. 子集和自动凑单（`_find_subset_match`）采用带后缀和剪枝与记忆化的确定性 DFS 并设置 `max_steps = 50000` 防护上限；若单个主体同时存在极大量且金额高度近似的 `PENDING` 提现单，理论上可能触达步数上限而回退为 `UNMATCHED`。
  2. `compute_entity_balances_in_tx` 针对 `PLATFORM`/`TAX` 会扫描该币种的全部 `ledger_entries`（虽有 `currency+recorded_at_key` 索引），在超大规模订单量下不如预聚合快照表快速；但当前基准规模下换取了零同步漂移和完整 `as_of` 回溯精度。
  3. 仅处理 `base_currency -> quote_currency` 的精确方向牌价，不做隐式倒数反推（契约要求未配置异币种牌价时直接拒绝）。
  4. `recalculate_rebates` 对跨年度复杂多次 `ASSUME_LIABILITIES` 链式过户场景下，历史 `ADJUSTMENT` 按 `merchant_id` 汇总；若某门店年内先发生过 `settle-brackets` 月度调整再发生 `ASSUME_LIABILITIES` 过户，原商家承担的月度调整不会自动迁入新商家 `prior_adj`（普通无年内月度重算后再承债过户场景已准确处理）。
  5. `orgs/upsert` 防环校验基于 `effective_from` 最新已知态，未对历史过去时点的任意乱序插入做全时间区间环检测。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 全科目五方守恒强断言、多税率与联合补贴券分摊，以及多次奇数分部分退款基于累计比例轧差（退满 100% 强制归零，无 ±1 分尾差） | `settlement_engine.py`: `_format_splits`、`compute_completion_settlement`、`compute_cancellation_settlement`、`compute_refund_settlement` | 通过 `CONTRACT.md` `ORD_1001`/`ORD_1002` 对拍、`EXCLUSIVE`+`GROSS_EX_TAX` 券算例、以及 3 次奇数分 `ORDER_ABORTED` 部分退款后六科目全部精确归 `"0.00"` 验证 |
| C2 | Round 1 → Round 2 → Round 3 在线 SQLite 非破坏性表结构迁移（零 `DROP TABLE`），老单直接支持 Round 2/3 退款、阶梯回补、承债过户与年度重算 | `schema.py`: `ensure_column`、`init_schema`；`order_service.py`: `_hydrate_order_for_refund`；`finance_service.py`: `_hydrate_r1_commissions` | 实际按 `snapshots/round1 → snapshots/round2 → workspace` 顺序挂载同一 SQLite 文件（不执行 `/admin/reset`），完成老单多次部分退款、承债过户与封账重算验证 |
| C3 | 营销活动预算池、单次优惠券与多主体提现在 `BEGIN IMMEDIATE` 写事务内原子校验与扣减，穿仓欠款实时衍生并在释放/追偿时优先冲抵 | `campaign_service.py`: `reserve_coupons_for_order`；`treasury_service.py`: `request_withdrawal`；`ledger_service.py`: `compute_entity_balances_in_tx`、`clawback_debt` | 15 并发抢预算 `100.00`（单笔补贴 `14.00`）严格 `7` 成 `8` 败耗资 `98.00`；10 并发提现 `100.00`（余额 `390.00`）严格 `3` 成 `7` 败；VAS 穿仓 `59.50` 后经 `clawback` 自动释放成熟待结款归零 |
| C4 | 超额累进分段计费与退单跌破门槛回补、双模式门店过户（含 `ASSUME_LIABILITIES` 不改写已关账分录的在途重定向）及封账期自动寻址落账 | `rule_service.py`: `compute_progressive_commission`、`resolve_effective_rule`；`org_service.py`: `transfer_store`、`get_assumed_liability_owner`、`get_pending_owner_override_map`；`treasury_service.py`: `resolve_open_period`、`close_period`；`finance_service.py`: `settle_brackets`、`recalculate_rebates` | 实测 `10000` 大单全退跌破档位后 `settle-brackets` 精确补差 `200/50/-250` 且跨 `settlement_id` 幂等；`2026-01` 封账后过户/退款/返点自动落入 `2026-02` / `2027-01` 且 `2026-01` `entry_count` 不变；`recalculate_rebates` 跨 `recalc_id` 幂等 |
| C5 | 乱序事件暂存汇合（先到 `complete`/`cancel`/`refund` 与先到银行回单自动补偿）及 `X-Fault-After-Writes`/`atomic=true` 中途故障完整原子回滚 | `order_service.py`: `create_order`、`complete_order`、`cancel_order`、`create_refund`、`_drain_pending_refunds`；`treasury_service.py`: `reconcile_bank_statements`、`_try_match_statement_in_tx`、`_retry_unmatched_statements_for`、`bank_return`；`db.py`: `DatabaseManager.transaction`、`check_stage_fault` | 实测乱序 `cancel` 返回 `202 PENDING_CREATE` 后建单自动汇合；乱序银行回单返回 `UNMATCHED` 后提现自动核销为 `RECONCILED`；`X-Fault-After-Writes` 注入与 `atomic=true` 负金额批处理全部完整回滚 |
