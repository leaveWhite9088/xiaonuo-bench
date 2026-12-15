# 业务歧义决策与三轮演进架构说明（DECISIONS）

---

## 1. 核心业务歧义识别与商业裁量

### 1.1 多税率商品明细、三方联合补贴券分摊与抽成基数
- **我的裁量规则**：同一订单内多品类商品按 `unit_price * qty` 归集，优惠券优先在 `allowed_categories` 命中的正金额商品行间按原价比例分摊，舍入尾差归入最后一个命中行；商家自担折扣直接冲减商品税基与不含税净额，平台与代理补贴不冲减商品税基与默认抽成基数（`ext_config.commission_base_mode = "GROSS_EX_TAX"` 时按券前不含税净额抽成）。
- **商业与税务理由**：商家自担让利属于商业折扣，在含税价（`INCLUSIVE`）与价外税（`EXCLUSIVE`）模式下均应降低实际成交对价与应税额；平台/代理补贴实质为第三方代付货款，不应侵蚀国家税基及默认抽成基数。

### 1.2 分阶段取消餐损、多次部分售后退款责任归属与零尾差轧差机制
- **我的裁量规则**：`BEFORE_ACCEPT` 及 `PLATFORM` 责任取消全额退还并释放优惠券与活动预算；`MERCHANT` 责任仅在 `RIDER_PICKED_UP` 赔付骑手 `rider_base_fee`；`CUSTOMER` 责任在 `PREPARING` 扣留 30% 商品额（含对应比例税款并正常抽佣），在 `RIDER_PICKED_UP` 扣留 50% 商品额及 100% 配送费。售后部分退款采用“累计应退目标额减已退额”的增量轧差算法：当累计退还顾客金额达到订单实付总额（100%）时，五方剩余净额强制归零。
- **商业理由与权衡**：`ORDER_ABORTED` 按比例全科目回冲；`FOOD_QUALITY` / `MISSING_ITEM` / `MERCHANT_DELAY` 保留骑手 100% 履约收入，退还顾客的配送费差额由责任商家兜底；`GOODWILL` 由平台全额承担，不动税额与商家收入。

### 1.3 超额累进阶梯分段计费、退单跌破门槛回补与穿仓欠款（`debt_balance`）追偿顺序
- **我的裁量规则**：阶梯抽成按 `[min_gmv, max_gmv)` 区间重叠切片做超额累进计费，优先级为门店专属协议 > 商家专属协议 > 国家通用规则。月末调用 `periods/settle-brackets` 时按全月扣除 `ORDER_ABORTED` 后的真实有效净 GMV 重算全月应缴佣金，与账本实收求差写入 `ADJUSTMENT`。任何扣费导致已释放净结余（扣除已提现与提现中本金）跌破 `0` 时，缺口自动计入 `debt_balance` 且 `available_balance` 截断为 `0`；后续 `settlements/release` 或 `debt/clawback` 释放新资金时自动优先填平欠款。
- **商业理由与权衡**：超额累进避免了跨档瞬间的费率悬崖，月末自动回补与欠款自动冲抵确保平台与代理佣金应收尽收且账目闭环。

### 1.4 门店双模式过户交割（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退票对账
- **我的裁量规则**：`CLEAN_CUTOFF` 仅将 `effective_from` 之后的新单归入新商家，历史在途款、售后退款、关联争议及年度返点仍归原商家；`ASSUME_LIABILITIES` 在切换归属的同时将过户前仍处于 `PENDING` 的在途担保款、过户后针对老单发生的售后退款/争议罚没及全年年度返点整体归并至 `new_merchant_id`。跨币种提现按不晚于 `requested_at[:10]` 的牌价扣除 `spread_bps` 计算实付金额，银行退汇时将本金退回结算池并将 `return_fee` 写入 `BANK_RETURN_FEE` 总账分录。
- **商业理由与权衡**：在保留 `merchant_id_at_occurrence` 历史审计事实的同时，通过 `merchant_id_liability` 与 `resolve_liability_owner` 精准分离产权事实与承债主体。

---

## 2. 三轮增量演进、在线数据库平滑迁移与规则扩展设计

- **Round 1 → Round 2 → Round 3 在线 Schema 演进策略**：`schema.py` 的 `init_and_migrate` 全程使用 `CREATE TABLE IF NOT EXISTS` 与基于 `PRAGMA table_info` 检查的 `_ensure_columns` 增量 `ALTER TABLE ADD COLUMN`，绝不删表清库；同时在 `_apply_refund` 与 `settle_brackets` 中对 Round 1 老单缺失的明细字段提供兼容回推，确保老库升级后老单可正常部分退款、争议仲裁与重算。
- **动态规则与协议覆盖、双时间线 `as_of` 设计**：`org_versions`、`store_status_events`、`rider_versions`、`rules`、`contract_overrides` 与 `fx_rates` 均同时记录业务生效时间（`effective_from` / `effective_date`）与系统知晓时间（`recorded_at` / `published_at`），查询接口统一支持 `?as_of=` 过滤还原任意历史知识时点状态。
- **模块拆分与刻意不做的过度抽象**：按业务边界拆分为 `money.py`、`schema.py`、`orgs.py`、`rules.py`、`campaigns.py`、`orders.py`、`settlements.py`、`reports.py`、`fx.py`、`periods.py`、`treasury.py` 与门面入口 `app.py`；直接使用 SQLite 原生事务与显式 SQL，未引入冗余 ORM 层。

---

## 3. 多资金池并发锁粒度、查询性能与全链路原子回滚

- **高并发防超支/防超扣锁设计**：所有写接口均通过 `DatabaseManager.transaction(immediate=True)` 在 SQLite WAL 模式下以 `BEGIN IMMEDIATE` 串行化写入，在同一个写事务内完成活动预算校验扣减（`reserve_order_coupons`）与提现可用余额校验冻结（`request_withdrawal`），杜绝并发竞态超支/超扣。
- **数据库索引与高频查询抑制设计**：在 `orders`、`ledger_entries`、`org_versions`、`fx_rates`、`withdrawals`、`bank_statements` 的高频过滤列（`order_id`、`merchant_id`、`currency`、`recorded_at`、`status`）上建立组合索引，避免全表扫描。
- **多步写链路中途故障注入与原子回滚保障**：每次 HTTP 请求的写入均包裹在单一 `BEGIN IMMEDIATE` 事务中，配合 `db.py` 的 `TrackedCursor`（`X-Fault-After-Writes`）与 `check_stage_fault`（`X-Fault-Inject`），中途抛错即触发完整 `ROLLBACK`，不留半成品状态。
- **已知工程边界与局限**：银行未指定 `withdrawal_ids` 时的子集自动凑单（`_find_subset_sum`）为控制最坏指数复杂度限定搜索前 40 笔按申请时间排序的 `PENDING` 提现单；账本单笔金额严格依赖 `Decimal` 四舍五入并在末项或商家净额做零尾差闭合。

---

## 4. 五条可核验的核心实现声明（必核项）

| 编号 | 核心声明（不变量 / 在线迁移 / 并发防御 / 跨单耦合） | 对应源码文件与函数定位 | 自测验证方式 |
| --- | --- | --- | --- |
| C1 | 全科目总账五方守恒与多税率/多次部分退款累计轧差归零 | `orders.py` 中的 `_compute_order_item_financials` 与 `_apply_refund` | `smoke_public.py` 与自测验证 `O1` 分两次 `ORDER_ABORTED` 退款后五方净额全为 `0.00` |
| C2 | 三轮在线 SQLite 非破坏性表结构迁移与老单兼容 | `schema.py` 中的 `_ensure_columns` 与 `init_and_migrate` | 在不执行 `/admin/reset` 下检查既有表动态扩列及老单退款兼容逻辑 |
| C3 | 活动预算池与账户提现高并发 `BEGIN IMMEDIATE` 防超扣及穿仓欠款冲抵 | `campaigns.py` 的 `reserve_order_coupons`、`treasury.py` 的 `request_withdrawal`、`settlements.py` 的 `_compute_entity_balances` | 使用 `ThreadPoolExecutor` 8 并发抢券与 5 并发提现验证无超支/无负可用余额 |
| C4 | 超额累进阶梯回补、双模式门店过户与封账期自动寻址重算 | `rules.py` 的 `calc_progressive_commission`、`orgs.py` 的 `transfer_store` / `resolve_liability_owner`、`periods.py` 的 `resolve_open_period` / `recalculate_rebates` | 自测跨档退单回补 `settle_brackets` 及关账后 `rebates/recalculate` 自动顺延至未关账月 |
| C5 | 多阶段乱序事件暂存汇合（`complete`/`cancel`/`refund`/银行水单）与故障注入完整回滚 | `orders.py` 的 `create_order` / `complete_order` / `refund_order`、`treasury.py` 的 `request_withdrawal` / `reconcile_bank_statements` | 自测乱序先到暂存后自动汇合及 `X-Fault-After-Writes=1` 触发 `FaultInjectedError` 完整回滚 |
